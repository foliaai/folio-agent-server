# Agent · 选择权、证据归属与严格复核

[返回 RFC-001](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/README.md) · [实测与待验项](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/07_local_validation.md)

设计中的代码片段用于说明方案，行号以提案时的代码为准。当前实现见[知识客户端](../../../src/tools/knowledge_mcp.py)和[委托测试](../../../test/unit/test_subagent_background.py)。

背景：[首页五题分析](background/D2-D3-D4-20261221/README.md) → [工具与委托的选型分析](background/knowledge-tools-and-agents.md)。通用外部工具的接入决策见 [ADR-0005](../../adr/0005-外部工具经skill-server网关接入.md)。

[协议](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/01_protocol.md) · [状态与时序](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/02_data_flow.md) · [验收](02_testing_and_acceptance.md)

**范围**：同一主智能体在普通和隔离两种上下文中选择工具或委托。保留所有旧协议、现有调研 Agent 和外部工具；不新增 SQL 表、另一套检索代码或新的问句分类器。

## 1. 装配和身份

```python
# CURRENT CODE — src/runtime/agent_loop.py:521-523 — DO NOT MODIFY HERE
if inline:
    settings.tool_choice = "ask_knowledge_agent"
```

```python
# Proposed: illustrative run_turn wiring
root = build_root(user_message, verified_principal, selected_scope)
knowledge = await knowledge_tools(root) if root.knowledge_enabled else []
tools = knowledge + delegation_tools(root)
if not root.strict:
    tools += build_homepage_tools() + await external_tools_for_mentions(root)
return await run_parent(root, tools, publish=EvidenceGate(root))
```

| 文件 | 改动 |
| --- | --- |
| `api/routes/ws/chat.py:224-229`、`src/runtime/session_runtime.py` | auth-core 可接受多个 WS 通道，当前运行时只取 `?token`。绑定本次实际验签的认证材料和用户到根上下文；凭证缺失、过期或仅开发身份不申请授权；不能回用另一订阅者凭证 |
| `src/runtime/knowledge_scope.py` | 将 `inline_ids` 扩为一次解析产生原始有序目标和去重库集合，保留旧校验；任务和工具都不能增改目标 |
| `src/tools/knowledge_mcp.py`（新增） | 从 Skill 专用清单构造六个 `FunctionTool`；在本地进程按 revision 缓存验证过的 schema，固定顺序，无用户状态；调用时绑定本根，按需 single-flight 换授权 |
| `src/runtime/agent_loop.py`、`src/subagent/profile.py` | 仅 v1 同时撤销强制选择、原句覆盖、提示中“必须委托”及 strict 提前返回；保留旧版开关。`mcp://` 仅过滤真实外部工具，不能误删知识组；`kb://` 不开放外部工具 |
| `src/subagent/knowledge/client.py`、`runner.py` | 新任务入口及 SSE 校验，旧接口保持原调用。明确保留 `answer_kind`、消耗和引用重编号，拒绝跨根结果；不让错误文案成为证据 |

主模型提示建议：“需要明确操作结果时直接用工具；需要独立阅读、核对口径或隔离大量材料时，可交付一个自包含的任务。已查明的部分不要重复搜索；不要把未找到写成未报告。资料范围由系统绑定。” 不提供按类别选路表，不要求先搜索再委托。

正常清单通过启动预取和后台刷新保持可直接选择。**若选择前网关就不可达**，不把失效清单当可执行工具，提供“直查暂不可用”的运行时说明和同范围委托入口，不强制调用它；旧版与新版不得在同一根交替使用。**若选择后明确连接失败**，将类型化错误作为工具结果交给主模型。若 AKS 已返回权限拒绝则锁定该根的知识工具与知识委托，任务服务也检查拒绝状态；即使模型同时提出两条请求也不得使用另一条结果发布被拒绝的事实。

## 2. 运行时的最小数据结构

```text
RootContext
  principal, session_id, turn_id, mode, targets, strict, deadline, version
  grant_future, approved_operations, remaining_calls, denied, cancellation
  ResourceMap: fN/kN → stable locator (not persisted)
  EvidenceLedger: call_id → sources, coverage, status, admitted_aliases
  pending: call_id → task state
```

`ToolDeps` 仅持本次运行上下文引用；SDK 工具实例、全局 MCP 清单和连接器不捕获用户。每次 Tool 调用检查模式和拒绝状态，校验参数，短引用解码，发送限定请求。结果返回再次检查根状态及来源；按单根锁去重登记，向模型交付紧凑的定位、出处、窗口、缺失情况。`CitationRegistry.register` 负责会话编号，不再用全会话 `resolve` 的命中作为本次核实证明。对于包含来源编号的非根输出，原有预览与会话编号仍兼容。

对同一根相同操作、参数、资源位置与范围只合并**同时进行**的只读请求；预览升级原文、不同窗口、授权变更、补查矛盾、切换文件副本不去重。对已委托目标以 `call_id` 跟踪，收到结果前展示运行中，不再次派发相同请求。建议每根上限 12 次知识操作、120s，AKS 子任务仍服从其原有更小限制；父子共用 AKS 侧根计数，包含同范围换路；拒绝、跳过、审核单独记账。不通过截断完整任务来满足延迟目标。

**复杂任务收尾（方案 B）**：主模型自行决定直查还是委托，多指标、跨章节任务提示优先考虑尽早委托，不按问题文本硬路由。仅对本轮有 `n` 个行内引用的请求提供可选 `target_pos`，取值 `0..n-1`，按出现位置而非去重后的库数计。无效位置返回本地参数错误，禁止自动改为全范围执行。直查在合并并发重复项后、首个异步等待前预占额度，不改授权正文。已查证的相同片段、相同窗口只向模型重复发送定位和 `repeated` 标记，不缓存授权或跳过后端检查。

模型根据 `remaining_calls` 和阶段提示收敛。超过本地余量的同批请求明确标记未执行，不发往 AKS；指定资料轮在额度用完或进入最后一个 SDK 轮次时关闭工具，仅依据本轮有效引用回答，原有覆盖校验和严格复核不变。**本地预防性收尾不等于服务端拒绝**：实际收到权限拒绝、服务端预算错误或未知故障仍按协议终止，不用已返回的资料绕过拒绝。

## 3. 结果、流式和停止

`SubagentNotification` 保留 `result_text,citations,web_sources,status`，新增可选 `turn_id,coverage,gaps,answer_kind` 与目录结果引用，通用 `TaskResult` 负责将本地研究、远端知识的现有返回值投影成结论、出处、缺口；步骤与 stats 只供运行时和前端。严格轮同步等待同一个执行器并屏蔽未审内容，不调用旧 `bg_manager.dispatch` 造成双重唤醒。普通轮 `subagent.stop` 只停指定任务；原 `stop` 不清后台任务，严格轮的附属等待随主轮取消。用户主动取消和权限撤销后任何迟到证据不可登记。

`_StreamBridge` 不能只在 `message.done` 拦截。`@` 与严格轮使用受限事件缓冲，不发草稿、推理和含正文的调试帧。主模型选择查证方式；若缺证，返回待查状态或受控澄清。已调用的结果只能支持本次操作确认的范围。混合任务对资料段落与其他来源分离；严格禁用独立调研、通常带工作区的 `code_execute` 及外部 MCP。审核器使用新 `ToolDeps`，无 session、用户授权或历史。复核通过再发最终正文与本轮引用；全文不充分就明确不足，不默认让审核模型重写答案。

## 4. 持久化兼容

`db/mongodb/models/agent_message.py` 的 `extra="ignore"` 会丢弃未声明字段。需要跨重启追溯的 `root_turn_id`、`knowledge_version` 显式声明为 `AgentMessage` 可选字段，沿 `TurnRecord → default_persist_turn → insert_turn/insert_assistant_message` 双路径传入；缺失为 legacy。不要存 grant 与映射。`ToolCallEntry` 沿用 `id/name/arguments/result_brief/time_ms`，严格只保存安全步骤，禁止 reviewer 原始上下文落库。`api/routes/v1/sessions.py:_build_segments` 从 `items` 回放，`items` 与 `SessionState.history` 写入前同步压缩，不能只改 UI 摘要。验证 `list_citations(limit=200)` 窗口下编号恢复；有陈旧 alias 不能满足本轮检查。Mongo 字段可选，无全量回填；MySQL 会话计数沿用原逻辑。`usage` 不把已计入子任务的 Token 再计入父请求，独立明细用于根汇总。
