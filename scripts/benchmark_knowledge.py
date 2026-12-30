"""Measure five independent homepage questions. Creates real chat history.

Set FOLIO_BENCH_TOKEN in the environment, then run from agent-server:
uv run python scripts/benchmark_knowledge.py --kb-id KB_ID
Only timing, counts and controlled labels are printed; the WS handshake is excluded.
"""

import argparse
import asyncio
import json
import os
import re
import time
from urllib.parse import urlsplit

from websockets.asyncio.client import connect


QUESTIONS = {
    "catalog": "有哪些文档？",
    "overview": "FastSegFormer 主要讲了什么？",
    "training": "FastSegFormer 的训练参数是什么？",
    "speed": "FastSegFormer 的推理速度是多少？",
    "comparison": "对比 FastSegFormer 论文中不同模型的训练参数和推理速度，未报告的请注明。",
}


class Timeline:
    """One explicit root, with optional background report or synchronous review."""

    def __init__(self):
        self.metrics = {}
        self.call_id = None
        self.trigger = None
        self.strict = False
        self.first_text = None
        self.sources = 0

    def _finish(self, ms, path):
        if self.first_text is None:
            raise ValueError("missing final answer")
        m = self.metrics
        m.update(path=path, total_ms=ms, final_first_text_ms=self.first_text, sources=self.sources)
        if "aks" in m:
            m["knowledge_requests"] = m["aks"].get("rounds")
            m["knowledge_tokens"] = m["aks"].get("tokens")
        if path == "direct":
            m.update(knowledge_requests=0, knowledge_tokens=0)
        if m.get("knowledge_requests") == 0:
            m["knowledge_tokens"] = 0
        if m.get("knowledge_tokens") is not None and "total_tokens" in m:
            m["all_tokens"] = m["total_tokens"] + m["knowledge_tokens"]
        return m

    def feed(self, event, data, ms):
        m = self.metrics
        if event == "error":
            raise ValueError("server error")
        if event == "turn.started":
            self.trigger = data["trigger"]
            self.first_text = None
            self.sources = 0
            if self.trigger == "user":
                self.strict = bool(data.get("knowledge_scope", {}).get("strict"))
                m["user_started_ms"] = ms
            elif self.call_id and self.call_id in data.get("subagent_ids", []):
                m["wakeup_started_ms"] = ms
            else:
                self.trigger = None
        elif event == "tool_call.started" and data["name"].startswith("mcp_folio_knowledge__"):
            m["direct_calls"] = m.get("direct_calls", 0) + 1
        elif event == "subagent.started" and data["name"] == "ask_knowledge_agent":
            if self.call_id:
                raise ValueError("multiple knowledge calls")
            self.call_id = data["id"]
            m["dispatch_ms"] = ms
        elif event == "subagent.done" and self.call_id and data["id"] == self.call_id:
            if data["status"] != "done" or not (self.strict or data.get("answer")):
                raise ValueError("knowledge call failed or empty")
            m["knowledge_done_ms"] = ms
            m["aks"] = {
                k: v for k, v in data["stats"].items()
                if isinstance(v, (int, float))
            }
            m["aks"]["llm_round_ms"] = {k: v for k, v in data["stats"].get("llm_round_ms", {}).items()
                                        if k.isdigit() and isinstance(v, (int, float))}
            m["tools"] = [
                {key: step[key] for key in ("time_ms", "items_added", "skipped")
                 if isinstance(step.get(key), (int, float))}
                for step in data.get("steps", []) if step.get("kind") == "tool"
            ]
        elif event == "content.reset" and self.trigger:
            self.first_text = None
        elif event == "content.delta" and self.trigger and data.get("text") and self.first_text is None:
            self.first_text = ms
        elif event == "message.done" and self.trigger:
            self.sources = len(data.get("citations") or [])
        elif event == "usage" and self.trigger:
            for key in ("input_tokens", "output_tokens", "total_tokens"):
                if isinstance(data.get(key), int):
                    m[key] = m.get(key, 0) + data[key]
        elif event == "turn.done" and self.trigger:
            if data.get("cancelled"):
                raise ValueError("cancelled")
            for key in ("model_requests", "http_attempts", "http_retries", "review_requests", "review_tokens",
                        "knowledge_requests", "knowledge_tokens"):
                if isinstance(data.get(key), int):
                    m[key] = m.get(key, 0) + data[key]
            if self.trigger == "user":
                m["first_turn_ms"] = ms - m["user_started_ms"]
                if data.get("knowledge_version") in ("legacy", "mcp_v1"):
                    m["version"] = data["knowledge_version"]
                if self.strict and m.get("version") == "legacy":
                    if "review_tokens" in m or not m.get("review_requests"):
                        m["total_tokens"] = m.get("review_tokens", 0)
                    return self._finish(ms, "legacy_strict")
                if not self.call_id and not m.get("direct_calls"):
                    raise ValueError("no knowledge operation")
                if not self.call_id or self.strict:
                    return self._finish(ms, "delegated" if self.call_id else "direct")
                return None
            if "aks" not in m:
                raise ValueError("incomplete wakeup")
            m["ready_wait_ms"] = round(m["wakeup_started_ms"] - m["knowledge_done_ms"], 2)
            m["wakeup_ms"] = round(ms - m["wakeup_started_ms"], 2)
            return self._finish(ms, "delegated")


async def measure(url, message, strict=False):
    timeline = Timeline()
    async with connect(url, subprotocols=["folio." + os.environ["FOLIO_BENCH_TOKEN"]], max_size=8_000_000) as ws:
        start = time.perf_counter()
        await ws.send(json.dumps({"type": "start", "data": {
            "message": message, "knowledge_scope": {"mode": "auto", "strict": strict},
        }}))
        while True:
            frame = json.loads(await ws.recv())
            ms = round((time.perf_counter() - start) * 1000, 2)
            result = timeline.feed(frame["type"], frame["data"], ms)
            if result:
                return result


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kb-id", required=True)
    parser.add_argument("--case", choices=QUESTIONS)
    parser.add_argument("--version", choices=("legacy", "mcp_v1"))
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--temperature", choices=("cold", "warm", "smoke"), default="smoke")
    parser.add_argument("--url", default="ws://127.0.0.1:8002/api/v1/chat/ws")
    args = parser.parse_args()
    endpoint = urlsplit(args.url)
    if endpoint.scheme != "wss" and not (
        endpoint.scheme == "ws" and endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        parser.error("Use wss or loopback ws")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.kb_id) or not os.getenv("FOLIO_BENCH_TOKEN"):
        parser.error("A valid --kb-id and FOLIO_BENCH_TOKEN are required")
    if args.temperature == "cold" and not args.case:
        parser.error("A cold sample requires a fresh instance and a single --case")
    if args.temperature != "smoke" and not args.version:
        parser.error("Pass --version to identify the cohort even on failure")
    for case, question in QUESTIONS.items():
        if args.case and case != args.case:
            continue
        metrics = {}
        try:
            async with asyncio.timeout(180):
                metrics = await measure(args.url, f"[@知识库](kb://{args.kb_id}) {question}", args.strict)
            outcome = "answered" if metrics["sources"] else "insufficient"
            if args.version and metrics.get("version") != args.version:
                outcome = "version_mismatch"
        except TimeoutError:
            outcome = "timeout"
        except Exception:
            outcome = "failed"
        print(json.dumps({"case": case, "strict": args.strict, "temperature": args.temperature,
                          "outcome": outcome, **metrics, "cohort": args.version}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
