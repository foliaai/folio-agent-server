#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：首页技能层与消息里的引用（src/skills、skill_view、run_turn 接线、start 帧校验）。

覆盖：技能服务客户端（取正文 / 各类取不到的原因）、引用的解析与剥离、按引用收窄外部工具、
对不上的引用的隐藏注记、skill_view 工具、首页主流程的装配（假运行器替掉模型，不发真实请求）。
"""

import httpx
import pytest

from api.routes.ws.chat import _has_question
from db.mongodb.repositories.agent_message_repo import AgentMessageRepository
from src.runtime import agent_loop
from src.runtime.session_runtime import _title_text
from src.skills.client import SkillFetchError, SkillServiceClient
from src.skills.mentions import (
    FORCED_BLOCK_MARKER,
    MAX_MENTIONS,
    Mention,
    build_unavailable_note,
    extract_mentions,
    split_mcp_mentions,
    strip_mentions,
)
from src.subagent.profile import BUILTIN_PROFILES
from src.tools.builtin.skill_view import load_skill_text
from src.tools.external import EXTERNAL_TOOLS_PROMPT
from src.tools.registry import TOOLS_REGISTRY, ToolDeps, build_homepage_tools

SKILL_BODY = "---\nname: research-report\n---\n\n# 调研报告生成\n\n## Procedure\n\n1. 拆解主题\n"
QUESTION = "10kΩ 的固定电阻有哪些"
# 输入框把选中项写进消息的三种引用（写法照 ZCode，见 src/skills/mentions.py）
SKILL_REF = "[$research-report](skill://research-report)"
MCP_REF = "[@元器件知识图谱](mcp://pcb-graph)"
MCP_TOOL_REF = "[@元器件知识图谱/run cypher](mcp://pcb-graph/run_cypher)"
MESSAGE = f"帮我 {SKILL_REF} 调研一下 {MCP_REF}"


def _detail(enabled=True, body=SKILL_BODY):
    return {
        "descriptor": {
            "name": "research-report",
            "description": "把调研性问题综合成 HTML 报告",
            "enabled": enabled,
            "source": "builtin",
        },
        "body": body,
        "files": ["templates/report.html"],
    }


def _ok(payload, status=200):
    return httpx.Response(status, json={"code": status, "message": "success", "data": payload})


def _client(calls, responses):
    """记录请求并按路径返回预设响应；responses 的值是响应或异常"""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"method": request.method, "path": request.url.path, "headers": dict(request.headers)})
        result = responses[request.url.path]
        if isinstance(result, Exception):
            raise result
        return result

    return SkillServiceClient("http://skill.test:8001", transport=httpx.MockTransport(handler))


class _BrokenClient:
    async def fetch_body(self, name: str):
        raise RuntimeError("意料之外的失败")


# ---------------------------------------------------------------------------
# 技能服务客户端
# ---------------------------------------------------------------------------


async def test_fetch_body_returns_skill():
    calls = []
    client = _client(calls, {"/skills/research-report": _ok(_detail())})

    got = await client.fetch_body("research-report")

    assert got.name == "research-report"
    assert got.body == SKILL_BODY
    assert got.description == "把调研性问题综合成 HTML 报告"
    assert [(c["method"], c["path"]) for c in calls] == [("GET", "/skills/research-report")]
    assert "authorization" not in calls[0]["headers"], "读接口开放，不带凭证"


@pytest.mark.parametrize(
    "response,reason",
    [
        (httpx.Response(404, json={"detail": "not found"}), "技能不存在或已被删除"),
        (httpx.Response(500), "HTTP 500"),
        (_ok(_detail(enabled=False)), "技能已停用"),
        (_ok(_detail(body="   ")), "技能没有正文"),
        (httpx.Response(200, text="not json"), "无法解析"),
    ],
)
async def test_fetch_body_failures(response, reason):
    client = _client([], {"/skills/research-report": response})

    with pytest.raises(SkillFetchError, match=reason):
        await client.fetch_body("research-report")


async def test_fetch_body_unreachable_and_bad_input():
    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    with pytest.raises(SkillFetchError, match="暂不可达"):
        await SkillServiceClient("http://skill.test:8001", transport=httpx.MockTransport(_down)).fetch_body(
            "research-report"
        )

    calls: list = []
    bad = _client(calls, {})
    for name in ("../internal/mcp/call", "a/b", "Research", ""):
        with pytest.raises(SkillFetchError, match="技能名不合法"):
            await bad.fetch_body(name)
    assert calls == [], "名字不合法时不发请求"

    with pytest.raises(SkillFetchError, match="未配置技能服务"):
        await SkillServiceClient("").fetch_body("research-report")


async def test_fetch_body_truncates_huge_body():
    client = _client([], {"/skills/research-report": _ok(_detail(body="x" * 50_000))})

    got = await client.fetch_body("research-report")

    assert len(got.body) == 40_000


# ---------------------------------------------------------------------------
# 消息里的引用：解析与剥离
# ---------------------------------------------------------------------------


def test_extract_mentions():
    got = extract_mentions(f"帮我 {SKILL_REF} 调研一下 {MCP_REF}，再看 {MCP_TOOL_REF}")

    assert got == [
        Mention("skill", "research-report", "research-report"),
        Mention("mcp", "元器件知识图谱", "pcb-graph"),
        Mention("mcp_tool", "元器件知识图谱/run cypher", "pcb-graph", "run_cypher"),
    ]
    assert [m.target for m in got] == [
        "skill://research-report",
        "mcp://pcb-graph",
        "mcp://pcb-graph/run_cypher",
    ]
    assert extract_mentions(QUESTION) == [] and extract_mentions("") == []


def test_extract_mentions_dedupes_by_target_and_keeps_order():
    """同一个标识引用两次只算一次（先出现的显示名生效）"""

    got = extract_mentions(f"{MCP_REF} 和 {SKILL_REF} 和 [@图谱](mcp://pcb-graph)")

    assert got == [
        Mention("mcp", "元器件知识图谱", "pcb-graph"),
        Mention("skill", "research-report", "research-report"),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "[$x](skill://../internal/mcp/call)",
        "[$x](skill://Research)",
        "[@x](mcp://pcb-graph/run cypher)",
        "[@x](mcp://pcb-graph/run_cypher/extra)",
        "[@x](skill://research-report)",  # 前缀与链接对不上
        "[$x](mcp://pcb-graph)",
        "[@x](file://pcb-graph)",
        "[@x](mcp://)",
        "[research-report](https://example.com/a)",
    ],
)
def test_invalid_mentions_are_plain_text(text):
    assert extract_mentions(f"你好 {text}") == [], "标识不合法的引用当普通文字，不报错"


def test_extract_mentions_is_capped():
    text = " ".join(f"[$s{i}](skill://s{i})" for i in range(MAX_MENTIONS + 5))

    assert [m.name for m in extract_mentions(text)] == [f"s{i}" for i in range(MAX_MENTIONS)]


def test_strip_mentions():
    assert strip_mentions(f"帮我 {SKILL_REF} 调研一下 {MCP_REF}") == "帮我  调研一下 ", "引用前后的文字与空白原样保留"
    assert strip_mentions(f"  帮我 {SKILL_REF}\n 调研一下 {MCP_REF} ", collapse=True) == "帮我 调研一下"
    assert strip_mentions(f" {SKILL_REF} {MCP_REF} ") == "   "
    assert strip_mentions("") == ""


def test_has_question():
    assert _has_question(f"帮我 {SKILL_REF} 调研一下")
    assert not _has_question(f"  {SKILL_REF} {MCP_REF}  "), "只有引用、没有问题文字"
    assert not _has_question("   ")
    # 文件 / 分组引用与技能 / MCP 引用同一口径：只有引用不成问题
    assert _has_question("把 [@销售数据.xlsx](file://a1b2c3d4e5f60718) 和上月对比")
    assert not _has_question(
        "  [@销售数据.xlsx](file://a1b2c3d4e5f60718) [@上传文件](folder://upload)  "
    ), "只有文件引用、没有问题文字"


# ---------------------------------------------------------------------------
# 按引用收窄外部工具 / 对不上的引用的隐藏注记
# ---------------------------------------------------------------------------

PCB_TOOLS = [
    "mcp_pcb-graph__inspect_graph_schema",
    "mcp_pcb-graph__query_by_spec",
    "mcp_pcb-graph__recall_reference_context",
    "mcp_pcb-graph__run_cypher",
    "mcp_pcb-graph__sample_property_values",
]


def test_split_mcp_mentions_whole_service():
    kept, missing = split_mcp_mentions(
        extract_mentions(f"{MCP_TOOL_REF} {MCP_REF}"),
        PCB_TOOLS + ["mcp_pcb-graph2__x", "mcp_weather__lookup"],
    )

    assert kept == PCB_TOOLS, "引用整个服务 = 它名下的全部工具；名字以它开头的别的服务（pcb-graph2）不算"
    assert missing == [], "同一个服务既整体引用、又引用了单个工具时以整体为准"


def test_split_mcp_mentions_single_tool_and_missing():
    kept, missing = split_mcp_mentions(
        extract_mentions(f"{SKILL_REF} {MCP_TOOL_REF} [@飞书](mcp://feishu) [@天气](mcp://weather/lookup)"),
        PCB_TOOLS + ["mcp_weather__lookup", "mcp_weather__forecast"],
    )

    assert kept == ["mcp_pcb-graph__run_cypher", "mcp_weather__lookup"], "引用单个工具只保留这一个"
    assert [m.target for m in missing] == ["mcp://feishu"], "技能引用不参与；引用的服务一个可用工具都没有才算对不上"
    assert split_mcp_mentions([], PCB_TOOLS) == ([], [])


def test_build_unavailable_note():
    assert build_unavailable_note([]) == ""

    _, missing = split_mcp_mentions(extract_mentions(f"{MCP_TOOL_REF} {MCP_REF}"), ["mcp_weather__lookup"])

    assert build_unavailable_note(missing) == (
        f"{FORCED_BLOCK_MARKER}\n"
        "用户在这条消息里引用了以下 MCP 服务 / 工具，但本轮不可用（已停用、已删除或服务不可达）。"
        "请如实告知用户，不要改用其他方式猜测结果：\n"
        "- mcp://pcb-graph（元器件知识图谱）"
    )
    long_label = build_unavailable_note([Mention("mcp", "长" * 100, "x")])
    assert f"- mcp://x（{'长' * 80}）" in long_label and "长" * 81 not in long_label, "显示名截到 80 字"


def test_user_text_keeps_mentions_and_strips_note():
    note = build_unavailable_note([Mention("mcp", "图谱", "gone")])
    content = f"{MESSAGE}\n\n{note}"

    assert AgentMessageRepository._user_text({"content": content}) == MESSAGE, "引用是用户发出的原文，保留"
    assert AgentMessageRepository._user_text({"content": [{"type": "text", "text": content}]}) == MESSAGE
    assert _title_text({"content": content}) == "帮我 调研一下", "会话标题取去掉引用后的问题文字"


# ---------------------------------------------------------------------------
# skill_view 工具
# ---------------------------------------------------------------------------


async def test_load_skill_text_appends_homepage_note():
    calls = []
    client = _client(calls, {"/skills/research-report": _ok(_detail())})

    text = await load_skill_text("research-report", client=client)

    assert [c["path"] for c in calls] == ["/skills/research-report"]
    assert text.startswith(f"以下是技能「research-report」的正文：\n\n{SKILL_BODY}")
    assert f"首页一轮最多 {agent_loop.MAX_TURNS} 步" in text, "步数上限跟着 agent_loop 的 MAX_TURNS 走"
    assert "最高优先级" in text and "不受「保持简洁」约束" in text


async def test_load_skill_text_failures_are_readable():
    gone = _client([], {"/skills/gone": httpx.Response(404, json={})})

    assert await load_skill_text("gone", client=gone) == (
        "技能「gone」加载失败：技能不存在或已被删除。请如实告知用户，不要假装已按该技能执行。"
    )
    assert await load_skill_text("research-report", client=_BrokenClient()) == (
        "技能「research-report」加载失败（RuntimeError）。请如实告知用户，不要假装已按该技能执行。"
    )


def test_skill_view_is_registered():
    tools = {t.name: t for t in build_homepage_tools()}

    assert list(tools) == [
        "web_search",
        "code_execute",
        "list_workspace_files",
        "read_workspace_file",
        "understand_image",
        "skill_view",
    ]
    assert "skill://技能名" in tools["skill_view"].description, "工具说明里写明引用的写法"
    assert tools["skill_view"].params_json_schema["required"] == ["name"]
    assert "skill_view" in [m.name for m in TOOLS_REGISTRY]


# ---------------------------------------------------------------------------
# 首页主流程装配（假运行器替掉模型）
# ---------------------------------------------------------------------------


class _FakeRunner:
    """记录 Agent 与本轮输入并回放一段空的流；不调用任何模型"""

    captured = None
    inputs = None

    @classmethod
    def run_streamed(cls, agent, input_items, context=None, max_turns=None, hooks=None):
        cls.captured = agent
        cls.inputs = input_items

        class _Result:
            context_wrapper = type("_CW", (), {"usage": None})()

            @staticmethod
            async def stream_events():
                for ev in ():  # 空的异步事件流：不产生任何帧
                    yield ev

            @staticmethod
            def to_input_list():
                # 与真实 SDK 一致：返回结构化的消息项（首轮无历史时输入是裸字符串）
                if isinstance(input_items, str):
                    return [{"role": "user", "content": input_items}]
                return list(input_items)

        return _Result()


def _tool(name, description="说明"):
    return type("_Tool", (), {"name": name, "description": description})()


def _builtin_names():
    return [t.name for t in build_homepage_tools()] + [p.tool_name for p in BUILTIN_PROFILES]


def _no_skill_client():
    raise AssertionError("run_turn 不该自己碰技能服务客户端：技能正文由模型调 skill_view 加载")


async def _run_turn(monkeypatch, *, external, message=QUESTION, **kwargs):
    """跑一轮真实的主流程（只替掉模型与外部工具清单），返回 (捕获到的 Agent, 本轮的用户输入)"""

    async def fake_external(**kw):
        return list(external)

    async def send(frame):
        pass

    monkeypatch.setattr(agent_loop, "Runner", _FakeRunner)
    monkeypatch.setattr(agent_loop, "get_chat_model", lambda model=None: None)
    monkeypatch.setattr(agent_loop, "load_external_tools", fake_external)
    monkeypatch.setattr(agent_loop, "get_skill_client", _no_skill_client, raising=False)

    await agent_loop.run_turn(
        send,
        agent_loop.SessionState(session_id="s1"),
        message,
        ToolDeps(user_id="u-alice"),
        **kwargs,
    )
    items = _FakeRunner.inputs
    # 首轮无历史：没有注记时输入是裸字符串，有注记时是 item list
    return _FakeRunner.captured, (items[-1] if isinstance(items, list) else items)


async def test_run_turn_mcp_tool_mention_narrows_external_tools(monkeypatch):
    message = f"查一下 {MCP_TOOL_REF} 能查到什么"
    agent, user = await _run_turn(
        monkeypatch, external=[_tool(n) for n in PCB_TOOLS] + [_tool("mcp_weather__lookup")], message=message
    )

    names = [t.name for t in agent.tools]
    assert names[: len(_builtin_names())] == _builtin_names(), "内置工具与子 agent 不受影响"
    assert names[len(_builtin_names()):] == ["mcp_pcb-graph__run_cypher"], "引用单个工具：本轮只开放它"
    assert agent.instructions == agent_loop.SYSTEM_PROMPT + EXTERNAL_TOOLS_PROMPT, "系统提示词不因引用而变"
    assert user == message, "能对上的引用不产生任何注入：模型看到的就是用户发出的消息"


async def test_run_turn_whole_mcp_service_mention(monkeypatch):
    message = f"查一下 {MCP_REF} 能查到什么"
    agent, user = await _run_turn(
        monkeypatch, external=[_tool(n) for n in PCB_TOOLS] + [_tool("mcp_weather__lookup")], message=message
    )

    assert [t.name for t in agent.tools][len(_builtin_names()):] == PCB_TOOLS, "别的服务本轮不开放"
    assert user == message


async def test_run_turn_missing_mcp_mention_gets_hidden_note(monkeypatch):
    message = "查一下 [@图谱](mcp://gone) 和 [@计算器](mcp://demo/nope)"
    agent, user = await _run_turn(
        monkeypatch, external=[_tool("mcp_demo__add", "相加"), _tool("mcp_weather__lookup")], message=message
    )

    assert [t.name for t in agent.tools][len(_builtin_names()):] == [], "引用的工具都不可用：外部工具一个不开放"
    note = (
        f"{FORCED_BLOCK_MARKER}\n"
        "用户在这条消息里引用了以下 MCP 服务 / 工具，但本轮不可用（已停用、已删除或服务不可达）。"
        "请如实告知用户，不要改用其他方式猜测结果：\n"
        "- mcp://gone（图谱）\n"
        "- mcp://demo/nope（计算器）"
    )
    assert user["content"] == f"{message}\n\n{note}", "注记只拼在当轮用户消息尾部"
    assert AgentMessageRepository._user_text(user) == message, "展示 / 回放只看到用户发出的原文"


async def test_run_turn_skill_mention_is_not_expanded_by_server(monkeypatch):
    message = f"帮我 {SKILL_REF} 调研一下 2026 年 RAG 主流架构"
    agent, user = await _run_turn(monkeypatch, external=[], message=message)

    assert user == message, "技能正文不再由服务端拼进消息：输入仍是裸字符串"
    assert "skill_view" in [t.name for t in agent.tools], "模型自己调 skill_view 加载"
    assert agent.instructions == agent_loop.SYSTEM_PROMPT
    assert "先调用 skill_view 加载该技能的正文" in agent_loop.SYSTEM_PROMPT, "引用规则是系统提示词里的固定说明"


async def test_run_turn_wakeup_turn_ignores_mentions(monkeypatch):
    """唤醒轮的提示词里装的是后台任务的回答：即使里面有引用的样子，也不算用户引用"""

    message = f"[系统通知：以下后台任务已结束]\n{MCP_REF}"
    agent, user = await _run_turn(
        monkeypatch,
        external=[_tool(n) for n in PCB_TOOLS] + [_tool("mcp_weather__lookup")],
        message=message,
        trigger="subagent",
    )

    assert [t.name for t in agent.tools][len(_builtin_names()):] == PCB_TOOLS + ["mcp_weather__lookup"]
    assert user == message


async def test_run_turn_without_mentions_is_untouched(monkeypatch):
    agent, user = await _run_turn(monkeypatch, external=[_tool("mcp_demo__add")])

    assert [t.name for t in agent.tools] == _builtin_names() + ["mcp_demo__add"]
    assert user == QUESTION, "没有注记时输入仍是裸字符串，与以往一致"


async def test_run_turn_note_goes_after_status_note(monkeypatch):
    status_note = "[后台任务状态]\n当前仍在后台运行的任务：- task_id=call_x：某问题"
    message = f"接着看 [@图谱](mcp://gone)"
    agent, user = await _run_turn(monkeypatch, external=[], message=message, status_note=status_note)

    text = user["content"]
    assert text.startswith(f"{message}\n\n{status_note}")
    assert text.index("[后台任务状态]") < text.index(FORCED_BLOCK_MARKER), "注记放在最后"
    assert AgentMessageRepository._user_text(user) == message
