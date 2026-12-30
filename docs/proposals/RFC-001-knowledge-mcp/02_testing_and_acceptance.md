# Agent · 验收与测试先行

[返回 RFC-001](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/README.md) · [实测与待验项](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/07_local_validation.md)

以下是验收标准与测试草案，不是测试结果。

[设计](01_design.md) · [跨系统](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/05_acceptance_overview.md)。扩展 `test/unit/test_subagent_background.py` 的脚本化 Runner、内存消息仓和假 AKS SSE，新增 `runtime` 夹具支持按顺序投递普通工具、子任务、复核及断连。示例为待实现测试，不是实测。

| ID | 优先级 | Given | When | Then |
| --- | --- | --- | --- | --- |
| AC-AGT-001 | P0 | auto、行内、selected、off，及显式外部 MCP | 组装工具 | 前三者各六项，不强制委托；off 双关闭；普通闲聊 0 次授权 |
| AC-AGT-002 | P0 | 显式资料、上一轮合法引用 | 模型直接无证据作答或引用旧标号 | 无事实草稿外流；只给受控缺证提示 |
| AC-AGT-003 | P0 | 严格正文、直查和委托两种选择 | 独立审核不通过、未覆盖段落或通过 | 失败不泄露；通过才发布一次；review 没有历史、网络或附件 |
| AC-AGT-004 | P0 | 网关不可用或拒绝 | 模型试图改为委托 | 仅前者可同范围执行一次，拒绝不会换路 |
| AC-AGT-005 | P0 | 直查与后台各有来源，任务早完成、抢占或取消 | 写库、重连、回放 | 目录有底部来源，子引用仅随相应汇报，迟到结果不重复显示 |
| AC-AGT-006 | P1 | SDK 逻辑轮中实际两次请求 | 完成调用并汇总 | 保留原 rounds 语义，实际请求数为 2，统计不重算 |
| AC-AGT-007 | P0 | low、显式资料、模型分多段回答 | 暂停最后一段、拆分引用和换行 | 第一段与本轮来源先到，无重复前缀；后续失效时清除未完成回答；严格轮不提前发布 |
| AC-AGT-008 | P0 | 多轮推理或仅上报用量 | 比较 WS 和回放 | 区间不含工具等待；推理用量缺失、0、正数可区分；不从请求档位推断思考事件 |
| AC-AGT-009 | P0 | 普通 `@`、目录和正文、low/high/off | 对照有序事件与 `trace` | 思考与工具顺序一致，未收到文字不补造；严格或已拒绝不下发原文 |
| AC-AGT-010 | P0 | 旧模型流吞掉取消异常 | 停止后立即提问，旧流再吐字 | 仅新轮可发送和写入，不出现旧轮的正文、结束或错误帧 |
| AC-AGT-011 | P0 | 无行内引用的 auto、selected、off | 正文、旁白生成拆帧旧编号或混合有效和无效标号 | 不发布、保存或借用历史来源；合法引用按本轮解析，普通无标号回答不强制检索 |
| AC-AGT-012 | P1 | 并行调用、SDK 占位 ID、长参数 | 核对开始帧、完成帧与历史记录 | 只按真实调用 ID 关联；展示参数 JSON 可解析、脱敏且与回放一致，工具实际输入不变 |

```python
import pytest

@pytest.mark.ac("AC-AGT-001")
@pytest.mark.parametrize("mode,count", [("auto",6),("inline",6),("selected",6),("off",0)])
async def test_visibility(runtime, mode, count):
    r = await runtime.assemble(mode, external_mention=True)
    assert len(r.knowledge_tools) == count and r.forced_tool is None
    assert r.has_knowledge_agent == bool(count) and r.grant_count == 0

@pytest.mark.ac("AC-AGT-002")
async def test_old_citation(runtime):
    r = await runtime.answer_with_old_mark()
    assert r.is_insufficient and "STALE_FACT" not in r.all_public_payloads

@pytest.mark.ac("AC-AGT-003")
@pytest.mark.parametrize("route", ["direct", "delegated"])
@pytest.mark.parametrize("audit", ["reject", "missing-paragraph", "pass"])
async def test_strict(runtime, route, audit):
    r = await runtime.strict(route, audit)
    assert r.review_count == 1 and not r.reviewer_has_external_context
    assert "DRAFT_FACT" not in r.before_review
    assert r.published_facts == int(audit == "pass")

@pytest.mark.ac("AC-AGT-004")
@pytest.mark.parametrize("code,count", [
    ("GATEWAY_UNAVAILABLE",1),("FORBIDDEN",0),("SCOPE_DENIED",0),("INVALID_RESULT",0),
])
async def test_same_scope(runtime, code, count):
    r = await runtime.try_delegation_after(code)
    assert r.task_scopes == [r.initial_scope] * count

@pytest.mark.ac("AC-AGT-005")
async def test_race(runtime):
    r = await runtime.complete_before_persist(cancel_other=True)
    assert r.direct_sources == ["catalog-A"] and r.wakeup_sources == ["chunk-B"]
    assert r.replayed == r.live and r.wakeup_count == 1

@pytest.mark.ac("AC-AGT-006")
async def test_accounting(runtime):
    r = await runtime.one_round_two_requests()
    assert (r.rounds, r.actual_requests) == (1,2)
    assert r.total_tokens == sum(r.request_tokens)
```

补测用户切换知识范围、同一根窗口补读、`off` 后反向手写工具、两个局部 `c1` 冲突、旧服务不识别范围、任务在途切换版本。保留现有 legacy 断言，按开关区分，不把强制委托旧测试直接删除。
