# folio 平台 WS 帧协议（§8.3 对照档）

> 双端实现对照：AKS（`src/service/chat/types.py`）与 agent-server（`src/runtime/ws_protocol.py`）。
> 约定：帧名与载荷字段保持一致；各自专属的帧在"专属"区；新增帧先改本档。

## C→S 帧

首页 `start.data` 另支持 `knowledge_scope`：省略或 `{"mode":"auto"}` 按需检索全部可读库；
`{"mode":"selected","knowledge_base_ids":["kb_a","kb_b"]}` 仅限所选库，由 AKS 校验；
`{"mode":"off"}` 不提供知识工具。仅 selected 接受 ID，空选择或格式错误返回 `error{phase:"start"}`。
每轮独立发送，修改不取消此前任务、也不清空历史。`turn.started` 和消息回放的 assistant 行携带本轮
`knowledge_scope`（缺省为自动）；恢复会话时取最近一次用户发起的轮次，忽略自动汇报。
`session.state.knowledge_scope` 若存在则为运行时最近一次用户发言的范围，包含还未落库的轮次。

首页 `@` 知识资料直接保留在 `message` 的原位置，例如
`依据[@规范](kb://kb_a/folder/f1)检查[@方案](kb://kb_b/file/f2)，再对照[@法规](kb://kb_c)`。
显示名的 `\`、`[`、`]` 使用工作区文件相同的反斜杠转义。最多 20 个不同目标，重复出现仍保留。
知识任务只接受原句；AKS `/api/chat/turns/scoped` 重新判权并将真实名称原位代入。
同库多个目标取并集（文件夹含子目录，显式整库包含全库），必须在选择器范围内。
引用只约束本轮，历史和选择器仍保存用户的会话范围，不持久化解析后的文件集合。

`knowledge_scope.strict: true` 仅允许 `selected` 或本轮有知识引用的 `auto`。
使用隔离的知识对话，不附带历史、工作区、外部工具或联网搜索。只有 AKS 返回本轮有效片段后，
才将原句和证据交给只开放无预载、无网络沙箱的主模型；核对返回的段落及引用编号后才发送正文。
仅在严格模式下 `content.delta` 一次返回整段。关闭知识库、缺少目标或混入附件、技能、MCP 时拒绝发送。
普通请求沿用 `/api/chat/turns`。部署顺序为 AKS、Agent、Web，旧 AKS 不支持新路径时不回退。

`POST /api/knowledge/base/mentions` 按名称查可读目录和文件；`GET/PATCH /api/v1/knowledge-preferences`
维护账号下的收藏、最近使用和组合（`favorite/recent/save/remove`），只存快捷方式，不授予权限。

`message.done`（最终回答）、`subagent.done`（后台调研）与相应回放记录可携带
`web_sources: [{title, url}]`。这是本轮联网搜索返回的去重网页，不等于正文逐条引用；
后台任务的来源随该任务的汇报返回，不并入派发轮或其他用户轮。

| 帧 | 载荷 | 说明 |
|---|---|---|
| `start` | `{message, model?, thinking_level?, session_id?, attachments?}` | 开始一轮主对话；同会话同时只允许一个进行中主 turn（后台子智能体运行期间仍可正常 `start`）。model 须在 `/api/v1/models` 清单内（服务端强制）；thinking_level 为 pi 标准档位（off/minimal/low/medium/high/xhigh/max），经 registry+adapter 翻译为厂商参数；attachments 为 `[{file_id, kind}]`，会话附件（见《会话附件与工作空间设计》§6.2）。**message 里的技能 / MCP 引用**（agent-server 专属，2026-12-10；输入框「/」菜单的选中项）：技能 `[$名字](skill://技能名)`、MCP 服务 `[@名字](mcp://服务)`、MCP 单个工具 `[@名字](mcp://服务/工具)`，可出现在文字任意位置、可多个。服务端解析全文：技能正文由模型自己调 `skill_view` 加载（不拼进消息）；引用了 MCP 时本轮外部工具只开放被引用的服务 / 工具，对不上可用工具的拼一段隐藏注记进当轮 user 消息尾部（展示与回放按 `[指定技能与工具]` 标记剥离）。只有引用、没有问题文字时回 `error{phase:"start", error:"empty message"}`。**message 里的文件 / 分组引用**（agent-server 专属，2026-12-10；输入框「@」菜单的选中项、工作区「添加到聊天」与拖拽）：文件 `[@文件名](file://文件ID)`、分组 `[@组名](folder://分组)`（分组 = 工作区的来源分组 `upload` / `agent`）。服务端把引用到的文件（分组展开成组内全部就绪的文件）并入本轮的附件装配，与 attachments 里的文件同一套校验与存根；帧没有新增字段，这些文件不计入 `attachments`、也不落进用户行的 `attachments`（气泡里显示的是行内引用）。帧附件与引用合计超过 20 个、引用的文件不存在或不可用时回 `error{phase:"start"}`。落库、回放、气泡用的都是 message 原文；会话标题取去掉引用后的问题文字。见 [ADR-0006](adr/0006-首页技能层与斜杠指定.md)、[ADR-0007](adr/0007-消息里的文件引用.md) |
| `stop` | `{session_id?}` | 取消当前进行中的主 turn（不中止后台运行中的子智能体） |
| `session.subscribe` | `{session_id}` | agent-server 专属：将当前 WS 绑定到指定会话并立即回推 `session.state` 快照（切会话 / 断连重连恢复实时进度） |
| `subagent.stop` | `{session_id, id}` | agent-server 专属：单独中止某一个运行中的后台子智能体（不影响主对话和其他子智能体） |
| `ping` | `{}` | 心跳 |

## S→C 帧（平台公共）

| 帧 | 载荷 | 说明 |
|---|---|---|
| `session.ready` | `{session_id}` | 用户发起的 turn 开始（AKS 含 user_message_id） |
| `turn.started` | `{session_id, trigger, subagent_ids?}` | agent-server 专属：任意一轮开始（`trigger`: `"user"` 用户发言 / `"subagent"` 后台子智能体完成后服务端自动唤醒） |
| `session.state` | `{session_id, turn_running, turn_trigger?, subagents}` | agent-server 专属：应答 `session.subscribe`，下发当前会话是否正在生成主回复及所有运行中后台子智能体的实时快照 `{id, name, question, status, steps, phase?, started_at}` |
| `thinking.delta` | `{session_id?, text}` | 思考链增量。（agent-server 实现注记，12-08：SDK 的思考增量有 `ResponseReasoningSummaryTextDeltaEvent` 和 `ResponseReasoningTextDeltaEvent` 两种事件，流桥都转成本帧；默认模型 deepseek 走的是后一种） |
| `content.delta` | `{session_id?, text}` | 正文增量。一轮里可以有多条消息：`message.done` 之前的增量属于同一条，前端一条一条分开排（调用工具之前说的话画在它后面的轨道上面） |
| `tool_call.started` | `{session_id?, index?, id, name}` | 工具调用开始 |
| `tool_call.args_delta` | `{session_id?, index?, id, text}` | 参数 JSON 增量 |
| `tool_call.completed` | `{session_id?, id, name, args, result_brief, time_ms}` | 工具执行完成（args 截断 500 字符、result_brief 截断 2000 字符）；子智能体工具在异步派发返回句柄时即完成该工具调用，不等待后台任务结束 |
| `message.done` | `{session_id?, message_id?, role, finish_reason, usage?, time_ms, citations?}` | 一条 assistant 消息完成。`citations` 是 agent-server 专属的可选字段：正文里被 `[cN]` 引用到的引用对象（形状见 `subagent.done`）。本轮最后一条消息在流结束后才发；它正文里一个标记都没有、但本轮（含唤醒批次）子 agent 带回了引用时，带上本轮的全部引用（前端平铺成"参考来源"）。没有引用时不带这个字段 |
| `turn.done` | `{session_id?, rounds, tool_calls_count, time_ms, ...}` | 一轮结束 |
| `usage` | `{session_id?, input_tokens, output_tokens, total_tokens, cached_tokens}` | token 用量（agent-server）；先于 `turn.done` 发出 |
| `error` | `{session_id?, phase, error, cancelled?}` | 错误（cancelled=true 表示被 stop 取消）。agent-server 专属可选字段 `preempted`：该轮是后台结果的自动汇报，且是被用户发言抢占而取消的（前端不据此改状态，随后紧跟新一轮的 `turn.started`） |
| `pong` | `{}` | 心跳应答 |

## 各端专属

| 帧 | 归属 | 说明 |
|---|---|---|
| `retrieval.started/progress/done`、`citation` | AKS | 知识库检索专属 |
| `tool.progress`、`tool_round.done` | AKS | AKS agent 模式工具执行细节 |
| `subagent.started` | agent-server | `{session_id?, id, name, task, started_at?}`。父模型发起一次子 agent 后台任务派发，紧跟在同 `id` 的 `tool_call.started` 之后。`name` 是子 agent 的工具名（`ask_knowledge_agent` / `ask_research_agent`），`task` 是它接下的任务文本，`started_at` 为服务端启动毫秒时间戳 |
| `subagent.progress` | agent-server | `{session_id?, id, step?, phase?}`。后台子 agent 异步上报的步骤级事件（可跨 turn 持续推送）；子 agent 内部的思考和逐字输出不外传。`step` 是一条步骤的新增或更新：带 `id` 时按 `id` 更新已有步骤，不带 `id` 时追加。步骤形状 `{id?, kind: tool\|note, name?, status: running\|done, stage?, time_ms?, args?, result_brief?, items_added?, text?}`——`kind=note` 是中间轮的旁白（只有 `text`），`name` 是子 agent 内部的原始工具名，`stage` 是检索 / 读图进度。`phase` 取 `thinking` / `writing`，只用来换界面上的状态文案 |
| `subagent.done` | agent-server | `{session_id?, id, name, status, question, steps, answer, citations, stats}`。后台子 agent 结束时发出（异步，晚于派发轮 `turn.done`；仅额度超限 `rejected` 时在派发当下立即发出）。`status` 取 `done` / `failed` / `cancelled` / `rejected`。`citations` 是带 `alias`（`cN`）的引用对象，编号已在会话内重排；`stats` 为 `{rounds?, tool_calls?, time_ms?, tokens?}`。同一份记录（去掉 `id`）原子回写到派发轮助手行的 `tool_calls[i].subagent` 上，回放接口原样返回（进行中落库为 `status: "running"`） |
| `budget.warning/exceeded` | agent-server | M4 预算护栏透出。**尚未实现**：agent-server 目前只定义了帧枚举（`ws_protocol.py`），没有代码发出 |

## 连接约定

- WS 端点：AKS `/api/chat/ws`、agent-server `/api/v1/chat/ws`（本地经 Caddy 网关 :4080，WS 透传零配置）
- 鉴权：握手 query `?token=<folio-auth RS256 JWT>`（浏览器 WS 无法带自定义 header）
- 模型清单：agent-server `GET /api/v1/models`（与 AKS `/api/chat/models` 同形；litellm / model_lake 双网关，环境变量同名——`MODEL_GATEWAY_TYPE` / `LITELLM_PROXY_URL` / `MODEL_LAKE_BASE` 等）
- 前端：已实现为独立 hook `useAgentChat`（web `lib/hooks/useAgentChat.ts`）——连接管理 / 心跳 / 重连 / 回放与 `useKnowledgeChat` 模式同源；没有做 `useAgentChat(endpoint, handlers)` 的泛化，事件分发仍是两个 hook 各自维护（2026-11-26 核对）
- 回放（agent-server `GET /api/v1/sessions/{id}/messages`，12-08 注记）：助手行的 `segments` 是从落库 items 派生的有序段，与实时帧拼出来的一致——`thinking`（带 `text`）、`tool`（`id` = call_id）、`text`（一条文字消息；`id` 是 items 里的序号 `msg-N`）。最后一条 `text` 只带 `"final": true`，正文取行上的 `content`；其余的 `text` 是调用工具之前 / 之间说的话
