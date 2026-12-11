# 子 agent 设计与实施方案（含知识系统子 agent）

> 状态：**已实现，待验收**（2026-12-07 起草并实现；三端代码完成、未提交；单测与本地真实链路、界面验证的结果见 §9。
> 2026-12-08 按用户看过本地效果后的意见，把一轮改成按发生顺序显示（D16），并让子 agent 那一行永远露在轨道外面（D17），见 §9.2 末尾、§9.3「显示顺序」）
> 同日（12-08）按用户确认把知识子 agent 的默认模型换成 deepseek，并在首页侧清洗回答里渲染不了的导航编号标记（D20 / D21），见 §4.3、§5.2、§9.6
> 同日晚（12-08）按用户要求把子 agent 改成后台异步执行、不再阻塞主对话（D22–D26，对标 ZCode 的"派发即返回句柄 + 完成后唤醒"），见 §9.7、`docs/ws-protocol.md`；12-09 把输入框下方的后台状态换成 ZCode 式胶囊（D27），见 §9.8
> 范围：`folio-agent-server`（主体）、`folio-aks-server`（新增一个流式接口）、`folio-web`（展示与引用）
> 上游：《智能体平台架构方案》§7（Subagent 成本护栏）、§8.3（WS 协议）、§11（M4）；
> [ADR-0002](adr/0002-技术选型-OpenAI-Agents-SDK与Pydantic-AI.md)（agent-as-tool）、
> [ADR-0004](adr/0004-内置工具保持SDK原生形态-撤回工具层只经MCP.md)、
> [ADR-0005](adr/0005-外部工具经skill-server网关接入.md)
> 审查通过后的动作：拆出 `adr/0006-子agent形态与知识系统子agent接入.md`；
> 在《智能体平台架构方案》《代码目录规划》《ws-protocol》里加实现注记（不改写原文）

## 0. 审查导览

**一句话**：首页 agent 多一种"子 agent"能力——把一件事交给另一个独立上下文的小 agent 去做，首页时间线上用一颗会眨眼的小球表示它，点开能看步骤和结果。第一版内置两个：知识子 agent（交给 AKS 的知识库对话去跑）和调研子 agent（本机跑，只带联网搜索）。

**方案要点**

- 结构：子 agent 的全部新代码收在 `src/subagent/` 一个包里，两种子 agent 是包里的两种执行器；两个核心循环（AKS 的 `chat_stream`、首页的 `run_turn`）只做接线。
- 链路：知识子 agent 由 agent-server 用 SSE 调 AKS 的新接口，带用户 JWT；AKS 内部建一次性会话、跑完、软删。调研子 agent 在 agent-server 进程内跑。
- 展示：时间线上一行，不写名字——会眨眼的吉祥物 + 一句它自己的话 + 已用时；点开是步骤列表和回答。这一行永远露在外面，不进可折叠的推理轨道（D17）。普通工具调用照旧是图标 + 工具名。主回答里的 `[cN]` 渲染成引用 chip。
- 限制：两个子 agent 都不设轮数上限、不设超时，跑到它们自己结束；用户点停止是唯一的中断方式。
- 存储：只加两个 Mongo 字段（工具记录里的 `subagent`、助手行上的 `citations`），无表结构变更。

**吉祥物**：B「软糖小球」（D15，已确认）。

## 1. 已定决策

| # | 决策 | 依据 |
|---|---|---|
| D1 | 子 agent 对父模型是一个工具，内部跑独立上下文的子循环；本地子 agent 用 SDK 的 `Agent.as_tool()` 实现 | 12-04 选型讨论；探针实测 12 个场景 |
| D2 | 一套配置结构、三种作者（平台内置 / 模型运行时写职责 / 用户 DIY）。第一版只做平台内置 | 12-04 |
| D3 | 知识子 agent 走知识系统自己的口子（agent 级），不拆工具、不经 MCP | 12-07 |
| D4 | 过程展示 = 时间线上一行 + 步骤列表 + 最终结果；内部思考和逐字输出不转发 | 12-07 |
| D5 | 引用内联到父模型的回答；引用对象由 AKS 产出自带展示信息；agent-server 不碰知识库数据库 | 12-07 |
| D6 | 本次做结构性护栏（深度 1、会话额度、并发）；token 预算账本（BudgetLedger）不在本次 | 架构方案 §7、§11 |
| D7 | AKS 里子 agent 的会话跑完就软删（现有的 `soft_delete_session()`），不加列 | 12-07 第二轮 |
| D8 | 第一版同时启用一个本地子 agent（调研：只带 `web_search`） | 12-07 第二轮 |
| D9 | web 侧不抽共享模块：需要的东西复制到 agent 目录，知识库对话的文件一个不动 | 12-07 第二轮 |
| D10 | 界面上不给子 agent 起名，文案用子 agent 的口吻；子 agent 必须有和普通工具不同的前端表达——一个小小的动态吉祥物（会眨眼） | 12-07 第二轮 |
| D11 | 知识子 agent 不设轮数上限，也不设超时，跑到它自己结束；用户点停止是唯一的中断方式 | 12-07 第二轮 |
| D12 | `kb_retrieval` 从首页下掉，整份删除（工具和代码都删）；以后查知识库只走知识子 agent。历史消息里它的调用仍能正常回放 | 12-07 第二轮，看过 §8 的真实对照后定 |
| D13 | 调研子 agent 同样不设轮数上限、不设超时 | 12-07 第三轮 |
| D14 | 吉祥物的样式要有立体感（球面的明暗、高光、投影），不能是平面图形；动效不变 | 12-07 第三轮 |
| D15 | 吉祥物用 B「软糖小球」 | 12-08 确认 |
| D16 | 一轮按发生顺序显示：模型在调用工具之前 / 之间说的话，画在它后面那段轨道的上面；最终回答在最后。不再把整轮的思考和工具全堆在正文之上 | 12-08 用户看过本地效果后提出 |
| D17 | 子 agent 那一行永远露在外面：不进可折叠的推理轨道，不跟着折叠——用了子 agent 就必须让用户看见。它的具体内容（步骤、回答）默认收起，可以展开 | 12-08 用户看过 D16 的效果后提出 |
| D20 | 知识子 agent 默认用 `deepseek-v4.1-flash`。默认模型配在 AKS（`config.toml [chat] headless_model_preset`，写角色名，具体模型随 AKS 的网关档案走；12-11 起，此前是写死模型 id 的 `headless_model`），一次性对话轮接口在调用方没带 `model` 时用它；思考档位缺省取该模型在知识库界面的默认档；模型不在清单里时退回后台默认档并告警。agent-server 继续只发 `query` | 12-08 用户确认；依据是对照实验，见 §9.6 |
| D21 | 子 agent 的回答在首页侧先清洗再重排引用编号：`[cN-sM]` 并成 `[cN]`，`[sN]` / `[dN]` 删掉，代码里的不动 | 同上。换模型只是降低概率，清洗才是保证 |
| D22 | 子 agent 在后台异步执行：工具调用当场返回句柄（`task_id` + "完成后自动通知、不要等、不要编造"），主轮不等后台任务结束。子 agent 的上下文隔离不变（只收到父模型写的那段任务文本） | 12-08 用户："阻塞主对话是我不愿意看到的"，要求学 ZCode 的思路改前后端 |
| D23 | 后台任务的生命周期归会话（`SessionRuntime`），不归 WS 连接、也不归派发它的那一轮：断连、刷新、切会话照常跑；点主对话框的停止只停当前主回复，不停后台任务 | 同上；刷新 / 切会话后靠 `session.subscribe` → `session.state` 对账恢复 |
| D24 | 后台任务结束（done / failed）后自动唤醒主对话汇报：主对话空闲就立刻起一轮，正忙就排队、把期间到达的多条合并成一轮。唤醒轮落**单条 assistant 行**（`trigger=subagent`），不造假的用户气泡；系统通知那一条 user item 只留在 LLM 上下文里 | 同上（方案评审时的推荐项） |
| D25 | 唤醒回复的优先级低于用户：用户发言可以抢占正在输出的唤醒回复（没汇报完的结果放回收件箱，用户这一轮结束后重新汇报）；用户手动停掉唤醒回复则那批结果并入下一次用户发言的上下文、不再自动重播——后台模式下真实结果只经由唤醒提示词进入主模型上下文，不能丢 | 实现时定下来的：否则后台汇报反过来会锁住输入框 |
| D26 | 单独停止：`subagent.stop` 只停一个后台任务，回 `cancelled`、不触发唤醒；`stop` 只停主回复。用户发言时仍在跑 / 刚被手动停掉的任务，以 `[后台任务状态]` 注记附在该轮输入尾部（展示文本剥离、不改系统提示词，保住前缀缓存） | 同上 |
| D27 | 输入框下方的后台状态显示照 ZCode 的形态，**不做通栏的框**：一个悬浮在输入框卡片上方、居中的小胶囊（32px、全圆角、发丝边：子 agent 吉祥物叠放最多 3 个 + 「后台处理中」+ 灰色小数字）；点开才向上弹出 320px 宽的浮层，每个任务是一行没有边框的条目（吉祥物 + 任务，第二行是已用时 · 当前动作，右侧幽灵「停止」）；点条目跳回对话里对应的那一行；全部结束自动消失。功能与之前的状态条相同，只换形态 | 12-09 用户："下方的状态显示应该参考 ZCode，不要用这种框的形式" |

## 2. 整体链路

```
浏览器 ──WS──► agent-server
                 │
                 │  run_turn（父 agent）
                 │    ├─ 工具 ask_knowledge_agent(question)          ← 知识子 agent
                 │    │    └─ KnowledgeRunner ──HTTP SSE，用户 JWT──► AKS
                 │    │                                 POST /api/chat/turns
                 │    │                  建一次性会话 → chat_stream → 软删会话
                 │    │    ◄── 步骤级事件（进度、工具开始 / 完成、旁白）──┘
                 │    │
                 │    └─ 工具 ask_research_agent(task)                ← 调研子 agent（本机）
                 │         └─ LocalRunner：新 Agent + as_tool，子循环里的每次工具调用报成步骤
                 │
                 │    父模型写最终回答（保留 [cN] 标记）
                 ◄── subagent.started / subagent.progress* / subagent.done
                 ◄── content.delta … message.done（带 citations）turn.done
浏览器
  时间线一行：会眨眼的吉祥物 + 一句状态 → 可展开的步骤列表和回答
  主回答：[cN] → 引用 chip；chip 的预览文字来自引用对象，
          原图和"打开原文档"由浏览器带登录态直接调 AKS（现有能力）
```

三个仓库各自的职责边界：

| 仓库 | 负责 | 不负责 |
|---|---|---|
| AKS | 跑一轮知识库对话；产出带展示信息的引用对象 | 首页的帧、首页的存储 |
| agent-server | 调度子 agent、转发步骤、重排引用编号、落库、发帧 | 解析检索结果、生成界面文案、查知识库的库 |
| web | 渲染一行、吉祥物、步骤、引用 chip；回放；工具名和阶段名的中文文案 | 组装数据 |

## 3. 代码结构与设计原则

### 3.1 六条原则

1. **一个概念一个包。** 子 agent 的新代码全部在 `src/subagent/`，两种子 agent 是包里的两种执行器。`agent_loop.py`、`chat.py` 只留接线。
2. **不往大文件里加逻辑。** `AgentChatPanel.tsx`（2978 行）、`useAgentChat.ts`（601 行）、AKS 的 `chat_service.py` 只做最小接线；新界面、新状态逻辑进新文件。
3. **传输、映射、组装分开。** HTTP/SSE 解析（client）、事件到步骤的转换（纯函数）、组装成工具（runner）各自成文件。纯函数不依赖网络，单测直接覆盖。
4. **一个数据形状只有一份定义。** 子 agent 的"步骤 / 结果"同时出现在 WS 帧、落库字段、前端类型三处，字段名逐一对应（§4.2）。
5. **不碰两个核心循环。** AKS 的 `ChatService.chat_stream` 只加一个开关；首页的 `run_turn` 只增加几处调用。
6. **先改协议文档再改代码。** 《ws-protocol》已有此约定。

### 3.2 agent-server：新增包 `src/subagent/`

> 这一节是设计时的示意。实现后的实际形状有几处不同（函数名、`finish` / `take` 的分工、工具耗时的记法等），逐条列在 §9.2，以代码为准。

```
src/subagent/
├── __init__.py
├── profile.py        # SubagentProfile：子 agent 的配置结构（三种作者共用）+ BUILTIN_PROFILES（两个内置）
├── guardrails.py     # SubagentLimits（config.toml [subagent] → 限制值，硬顶写在代码）
│                      # + 会话额度、并发信号量、失败文案。没有轮数上限，也没有超时（D11、D13）
├── bridge.py         # SubagentBridge（一轮一个）：执行器上报的事件 → subagent.* 帧的载荷 + 落库记录
├── runner.py         # SubagentRunner 协议 + TurnContext + run_guarded
│                      #   （额度 → 并发 → 失败文案，写一次两条执行路径共用）
├── local.py          # LocalRunner：profile → Agent → as_tool（调研子 agent；第二阶段"模型自定义"也走这里）
└── knowledge/
    ├── __init__.py
    ├── client.py     # AksChatTurnClient：发请求、读 SSE、取消。只管传输，读操作不设超时
    ├── steps.py      # AKS 帧 → 步骤 / 阶段。全是纯函数
    └── runner.py     # KnowledgeRunner：把 client、steps、bridge、引用登记组装成 ask_knowledge_agent

src/runtime/citations.py   # CitationRegistry：会话级引用编号的重排与解析
```

| 文件 | 职责 | 依赖 | 预估行数 |
|---|---|---|---|
| `profile.py` | `SubagentProfile`（name、kind、tool_name、description；本地类另有 instructions、tools 白名单）；`BUILTIN_PROFILES` 两条；`kind` 决定用哪个执行器 | 无 | 85 |
| `guardrails.py` | `SubagentLimits` + `limits_from_config`（做法同 `src/sandbox/limits.py`）；`admit()` 会话额度；`slot()` 并发；`failure_text()` 按错误类型给文案。没有轮数上限和超时（D11、D13） | config_manager | 130 |
| `bridge.py` | `SubagentBridge`：`on_step()`（新增或更新一条步骤）、`on_phase()`、`finish()`；维护每个调用的记录，产出 §4.2 的字典形状 | ws_protocol | 160 |
| `runner.py` | `TurnContext`（一轮的 send、bridge、deps、limits、citations）；`run_guarded()`；`build_subagent_tools()` | bridge、guardrails | 120 |
| `local.py` | `LocalRunner.make_tool()`：把 profile 编译成子 Agent；`as_tool(max_turns=NO_LIMIT)`（不设上限，原因见附录）；`on_stream` 把子循环里的每次工具调用报成一条步骤 | runner | 130 |
| `knowledge/client.py` | `AksChatTurnClient.stream()`：SSE 请求与解析、取消。`httpx.Timeout(connect=10, read=None)`——连接阶段限时，读不限时（D11）。内网直连的判断用 `src/utils/http_env.py` 的 `trust_env`（从 `external.py` 挪过来，见 §3.3） | httpx、env_manager | 170 |
| `knowledge/steps.py` | `frame_to_update()`、`frame_to_phase()`：AKS 帧 → 步骤的新增或更新、阶段（纯映射）。不生成给人看的文字 | 无 | 70 |
| `knowledge/runner.py` | `KnowledgeRunner.make_tool()`：`ask_knowledge_agent` 工具本体 | client、steps、runner、citations | 170 |
| `runtime/citations.py` | `CitationRegistry`：`register()` 重排编号、`renumber()` 改写正文标记、`resolve()` 取最终回答用到的引用 | 无 | 130 |

两个内置的子 agent（`profile.py` 示意）：

```python
BUILTIN_PROFILES = [
    SubagentProfile(
        name="knowledge", kind="knowledge", tool_name="ask_knowledge_agent",
        description="把要查资料的问题交给知识子 agent：它会自己在用户的知识库里检索、阅读、"
                    "比较，带着出处回答。",
    ),
    SubagentProfile(
        name="researcher", kind="local", tool_name="ask_research_agent",
        description="把需要多方查证的问题交给调研子 agent：它用联网搜索收集信息，归纳后汇报。",
        instructions="你是调研子 agent。用 web_search 查证，交叉比对多个来源，"
                     "结论里注明信息来自哪些网址；查不到就如实说。",
        tools=["web_search"],
    ),
]
```

**两条执行路径怎么统一。** `SubagentRunner` 只有一个方法 `make_tool(turn) -> FunctionTool`。两个执行器造出来的工具都经过 `run_guarded()`，所以额度、并发、失败文案只写一遍。这里没有超时，也没有轮数：两个子 agent 都跑到自己结束（D11、D13）。

```python
async def run_guarded(turn, call_id, body):
    verdict = turn.limits.admit(turn.session)        # 会话额度：超了直接回文案，不执行
    if verdict:
        return verdict
    async with turn.limits.slot():                    # 并发：超出的在这排队
        try:
            return await body()                       # 不设超时：用户点停止时整个任务被取消
        except Exception as e:
            return turn.limits.failure_text(e)
```

- 知识子 agent：`body` 是 `client.stream(...)`；执行中通过回调把步骤和阶段报给 bridge。轮数由 AKS 那边决定，本来就不设上限。
- 调研子 agent：`body` 是 `sub.as_tool(max_turns=NO_LIMIT, ...)` 造出的工具的 `on_invoke_tool`（在它外面包一层 `run_guarded`）；`on_stream` 把子循环里的工具调用报成步骤。`NO_LIMIT` 必须显式传：SDK 不传时默认 10 轮（见附录）。

### 3.3 agent-server：接线点

原则是只加调用、不加逻辑。

| 文件 | 位置 | 改动 |
|---|---|---|
| `src/runtime/ws_protocol.py` | :40-41 | `subagent.started` / `done` 的载荷注释改成实际形状；新增 `SUBAGENT_PROGRESS`；`MESSAGE_DONE` 注释加 `citations` |
| `src/runtime/agent_loop.py` | :293-303 | 工具装配追加 `build_subagent_tools(turn)`；子 agent 工具名并入 `reserved_names` |
| | :299 之前 | 创建 `SubagentBridge` 和 `TurnContext` |
| | :329-337 | `tool_called`：是子 agent 工具时多发一帧 `subagent.started` |
| | :338-376 | `tool_output`：`bridge.finish()` → 发 `subagent.done`；记录写进 `tool_records[i]["subagent"]` |
| | :391-404 | 最终回答产生后：`citations = session.citations.resolve(正文)`，`message.done` 带上 |
| | :77 | `SYSTEM_PROMPT` 追加三句：什么事交给知识子 agent、什么事交给调研子 agent；引用资料时保留 `[cN]` 标记；子 agent 已经给出结论时直接采用 |
| | :96 `SessionState` | 加 `citations`（`CitationRegistry`）、`spawn_count`（会话内已发起次数） |
| | :134 `TurnRecord` | 加 `citations` |
| `api/routes/ws/chat.py` | :343-352 | 重建会话时一并重建引用登记（进程重启后编号不回退） |
| | :88 `_persist_turn` | 透传 `citations` |
| `api/routes/v1/sessions.py` | :79-94 | `_to_message_item` 加 `citations` |
| `db/mongodb/models/agent_message.py` | :36-45 | 新增 `SubagentStepEntry`、`SubagentRecordEntry`；`ToolCallEntry` 加 `subagent` |
| | :95 之后 | `AgentMessage` 加 `citations` |
| `db/mongodb/repositories/agent_message_repo.py` | :70 | `insert_turn()` 加 `citations` 参数 |
| | 新增 | `list_citations(session_id)`：取该会话所有助手行的引用，供重建登记 |
| `src/tools/registry.py` | :43 | `TOOLS_REGISTRY` 加 `ask_knowledge_agent`、`ask_research_agent`（M3 表单的清单来源） |
| `src/tools/external.py` → `src/utils/http_env.py` | :69 | `trust_env()` 挪到 utils，`external.py` 改为引用。MCP 网关客户端和知识系统客户端共用，不让后者去依赖前者 |
| `src/utils/config_manager.py` | :140 附近 | `get_subagent_config()` |
| `config/config.toml` | `[sandbox]` 之后 | `[subagent]` 段 |
| `docs/ws-protocol.md` | 专属区 | `subagent.*` 载荷；`message.done` 加 `citations` |

`run_turn` 接线后的新增部分（示意）：

```python
bridge = SubagentBridge()
turn = TurnContext(send=send, bridge=bridge, deps=deps, session=session, limits=limits)
spawn_tools, spawn_names = build_subagent_tools(turn)
# ... tools=homepage_tools + external_tools + spawn_tools

# tool_called 分支里：
if name in spawn_names:
    await send(make_frame(ServerFrameType.SUBAGENT_STARTED, id=call_id, name=name, task=...))

# tool_output 分支里：
if name in spawn_names:
    record = bridge.finish(call_id)
    await send(make_frame(ServerFrameType.SUBAGENT_DONE, **record))
    tool_records[-1]["subagent"] = record

# 最终回答产生后：
cited = session.citations.resolve(result_text) or session.citations.turn_fallback()
# → message.done 带 citations；TurnRecord.citations = cited
```

`config.toml` 新增段：

```toml
[subagent]
max_per_session = 10              # 会话内子 agent 调用上限（两种子 agent 合计）
max_concurrent = 3                # 进程级并发，超出的排队
```

这里没有轮数、也没有超时的配置：两个子 agent 都不设（D11、D13）。硬顶写在代码里（同沙箱的做法）：`max_per_session ≤ 50`、`max_concurrent ≤ 16`。

**顺带下掉 `kb_retrieval`（D12，理由见 §8）。** 和子 agent 接线放在同一笔里做：先删后接的话，中间有一段时间首页没有任何查知识库的途径。三个仓库里引用它的地方都查过了，清单如下：

| 处理 | 位置 | 改什么 |
|---|---|---|
| 删 | `src/tools/builtin/kb_retrieval.py` | 整个文件 |
| 删 | `src/tools/registry.py` :45、:60、:68 | 注册表条目；`build_homepage_tools()` 里的 import 和列表项 |
| 删 | `src/runtime/agent_loop.py` :80 | 系统提示词里"用户资料相关问题用 kb_retrieval 检索知识库"那半句，换成上表里子 agent 的指引 |
| 改注释 | `src/tools/builtin/__init__.py` :1、`agent_loop.py` :10、`.env.example` :17、`src/utils/env_manager.py` :183、`registry.py` :28 | 提到 `kb_retrieval` 的说明文字 |
| 保留 | `AKS_BASE_URL`、`ToolDeps.auth_token` | 知识子 agent 的客户端同样要用它们 |
| 保留 | web `AgentChatPanel.tsx` :231、:252 | `kb_retrieval` 的名字和图标映射。历史消息里有它的调用，回放时要正常显示 |
| 保留 | 《架构方案》《代码目录规划》、ADR-0004、AKS 的团队知识库设计文档 | 历史文档不改写原文；按约定只在《架构方案》加一条实现注记 |

删完的检查：`src/`、`test/` 里 `grep kb_retrieval` 无结果；现有单测通过；一个带 `kb_retrieval` 调用的旧会话回放正常。

### 3.4 AKS：一个流式接口

```
api/routers/chat/turns.py                  # 新增：POST /api/chat/turns（SSE）
api/schemas/chat/turn.py                   # 新增：TurnRunRequest / TurnRunResult
src/service/chat/headless_turn_service.py  # 新增：一次性对话轮的编排
test/service/chat/test_headless_turn.py    # 新增
```

| 文件 | 位置 | 改动 |
|---|---|---|
| `api/routers/chat/__init__.py` | :28-31 | 挂上 turns 路由；文件头的挂载关系注释补一行 |
| `api/schemas/chat/__init__.py` | 导出清单 | 导出新 schema |
| `src/service/chat/types.py` | :152 `ChatRequest` | 加 `skip_title: bool = False` |
| `src/service/chat/chat_service.py` | :1437 | 条件改成 `if is_first_turn and assistant_msg_ids and not request.skip_title:` |

`chat_service.py` 只改这一行。不加这个开关的话，每次子 agent 调用都是一个新会话的首轮，都会在后台多花一次起标题的模型调用。

`HeadlessTurnService.run()` 的编排：

```python
async def run(self, body, user_id):
    session = self._sessions.create_session(          # 现有方法；返回 None 表示失败
        user_id=user_id, title="[首页助手] 知识查询", mode="agent",
        knowledge_base_ids=body.knowledge_base_ids, folder_id=body.folder_id,
        thinking_level=...,
    )
    text, agg, phase = "", TurnAggregate(), None       # 旁白缓冲 / 本轮汇总 / 当前阶段
    try:
        async for ev in self._chat.chat_stream(ChatRequest(
            session_id=session.session_id, user_id=user_id, query=body.query,
            skip_title=True,
        )):
            if ev.type == ERROR:
                yield frame("error", ev.data)          # 出错即收尾，后面不再有 result
                return
            elif ev.type == THINKING_DELTA:
                if phase != "thinking":                # 内容不外传，只报"在思考"
                    phase = "thinking"
                    yield frame("phase", {"value": phase})
            elif ev.type == CONTENT_DELTA:
                if phase != "writing":                 # 同上，只报"在写"
                    phase = "writing"
                    yield frame("phase", {"value": phase})
                text += ev.data["text"]                # 正文只累积，不下发
            elif ev.type == MESSAGE_DONE:
                agg.add_usage(ev.data["usage"])
                if not ev.data.get("tool_calls_count"):  # 最后一轮：正文是最终回答
                    agg.answer, agg.citations, text = text, ev.data["citations"], ""
            elif ev.type in STEP_EVENT_TYPES:          # 进度、工具开始 / 完成
                phase = None                           # 工具跑完，下一轮重新报阶段
                if text:                               # 后面还有步骤 → 已累积的正文是旁白
                    yield frame("note", {"text": text})
                    text = ""
                yield frame(*project(ev))              # 现有帧按白名单取字段
            elif ev.type == TURN_DONE:
                agg.stats = pick(ev.data, "rounds", "tool_calls_count", "total_time_ms")
        yield frame("result", agg.as_dict())
    finally:
        self._hide_later(session.session_id, user_id)  # 见下方"隐藏会话"
```

- **旁白的判定只有一条：一段正文后面还有步骤事件，它就是旁白。** AKS 的 `tool_call.started` 在流式阶段就发出，早于这一轮的 `message.done`；所以正文在第一个步骤事件到达时就被发出去，步骤列表里旁白排在它引出的工具前面。最后一轮没有工具调用（`message.done` 的 `tool_calls_count` 为 0），它的正文是最终回答，只出现在 `result` 里。
- **阶段提示（`phase`）。** 不设超时以后一轮可能很长：开发环境的真实样本里，最后一步到出结果之间 12 秒没有任何步骤事件（§5.1）。所以每一轮只报两次"还活着"——开始思考、开始写——思考和正文的内容都不外传。
- **不回读数据库。** 最终回答用到的引用、每一轮的用量在 `message.done` 里就有；轮数和耗时在 `turn.done` 里。`chat_stream` 先落库再发帧，两边一致。
- **出错即收尾。** `chat_stream` 的各个出错分支都是发完 `error` 就返回，不会再有最终回答，所以这里收到第一个 `error` 就结束流。
- **隐藏会话**（D7）：调用现有的 `soft_delete_session()`，会级联软删 Mongo 消息；会话列表的查询本来就只取 `deleted == 0`。放在独立的后台任务里做，客户端断开把请求任务取消时也不会漏。
- **不设读超时**（D11）：连接开到 `result` 或 `error` 为止，只有客户端断开才会停。agent-server 到 AKS 之间如果隔着有空闲超时的中间层，联调时在这里补一行每 15 秒的 SSE 注释心跳；现在不写。
- **模型**沿用 `create_session` 的默认档，第一版不开放选择。

### 3.5 web：新组件 + 接线

```
components/agent/subagent/
├── SubagentMascot.tsx           # 吉祥物：一颗有立体感的小球 + 四种眼形；SVG 渐变画质感，CSS 关键帧做动效
├── SubagentRow.tsx              # 时间线上那一行：吉祥物、一句状态、已用时、可展开
├── SubagentSteps.tsx            # 步骤列表（纯展示）
├── SubagentAnswer.tsx           # 知识子 agent 的回答原文：AgentMarkdown + citations
├── knowledgeToolDisplay.ts      # 副本：AKS 工具的中文名、图标、一行摘要、阶段文案
└── citationChips.tsx            # 副本：正文里的 [cN] → 引用 chip 的渲染逻辑

components/agent/CitationSources.tsx     # 新增：兜底的"参考来源"行
lib/agent-subagent.ts                    # 新增：帧类型、步骤 / 记录的类型、帧→状态的纯函数、行的状态文案
```

**知识库对话的文件一个不动（D9）。** 两处说明：`CitationChip.tsx` 本身是独立组件（入参只有 `index`、`citation`、`rawChunkId`），首页直接 import 用，不改它；写在 `MarkdownAnswer.tsx`（:41-:128、:171-:196）和 `KnowledgeChatPanel.tsx`（:271-:447）内部、没法单独引用的那几段，复制成上面两个副本。副本的文件头注明"复制自哪个文件哪一段"，方便以后对照。

**首页这边只做三件事**：把帧变成状态（`lib/agent-subagent.ts` 的纯函数）、把状态画出来（组件）、在下表几处接线。步骤里的 `name` 存的是原始工具名（AKS 的 `search_knowledge_base`，或首页自己的 `web_search`），中文名和摘要由前端翻译。

| 文件 | 位置 | 改动 |
|---|---|---|
| `lib/agent-chat-types.ts` | :41 `AgentToolCall` | 加 `subagent?` |
| | :57 `UiAgentMessage` | 加 `citations?` |
| | :83 `AgentServerFrame` | 加 `subagent.started / progress / done`；`message.done` 加 `citations?` |
| | :161 `AgentPersistedToolCall`、:170 `AgentMessageItem` | 加 `subagent?`、`citations?` |
| `lib/hooks/useAgentChat.ts` | :184 `handleFrame` | 加三个 `case`，各一行，委托给 `lib/agent-subagent.ts` 的纯函数 |
| | :81 `fromPersistedMessage` | 回放时带上 `subagent` 和 `citations` |
| `components/agent/AgentChatPanel.tsx` | :611 | 是子 agent 时渲染 `SubagentRow`，否则照旧 `TraceToolRow` |
| | :2178 | `<AgentMarkdown>` 传入 `citations`；下方挂 `CitationSources`。它只在"正文里没有 `[cN]`、但消息带 `citations`"时显示，由前端判断 |
| | :227 `getToolFriendlyName` | 加两行：`ask_knowledge_agent → 知识子 agent`、`ask_research_agent → 调研子 agent`。时间线那一行不显示它，这是给顶部"正在调用…"那类兜底文案用的 |
| `components/agent/AgentMarkdown.tsx` | :123 | 加可选 `citations` 入参；有值时文本节点走副本里的 chip 替换 |
| `app/globals.css` | 现有 `@keyframes` 之后 | 吉祥物的关键帧（眨眼、目光、完成时弹一下），见 §3.6 |

- **怎么判断"这一行是子 agent"**：工具名在名单里（`ask_knowledge_agent`、`ask_research_agent`），或记录上已经有 `subagent`。看工具名是为了 `tool_call.started` 和 `subagent.started` 两帧之间不闪出一帧普通工具行。
- **步骤里的工具名怎么翻译**：AKS 的工具查副本 `knowledgeToolDisplay.ts`；调研子 agent 会用到首页自己的工具（`web_search`），它们的中文名和摘要由 `AgentChatPanel` 把现成的 `getToolFriendlyName`、`extractToolSummary` 作为参数传给 `SubagentRow`，不复制也不搬动。
- **一轮内部的排列顺序**（12-08 补，D16 / D17）：实现时把"思考 / 工具 / 文字消息"做成了有序的段，文字画在它实际发生的位置，不再是一条轨道在上、正文在下；子 agent 的调用单独成块，露在轨道外面，不进轨道。做法见 §9.2 末尾几行。

### 3.6 吉祥物

普通工具调用是"图标 + 工具名 + 结果"。子 agent 不一样：它是另一个在干活的角色，所以不写名字（D10），用一颗会眨眼的小球 + 一句它自己的话来表示。

| 状态 | 眼睛 | 动作 | 行上的话（知识子 agent 为例） |
|---|---|---|---|
| 刚接手，还没有步骤 | 睁眼，往上看 | 慢眨眼 | 我来查一下… |
| 有步骤在进行 | 睁眼 | 每四秒左右眨一次，目光左右扫（像在翻资料） | 检索「FastSegFormer 网络结构」 |
| 在思考 / 在写，没有进行中的步骤 | 睁眼 | 同上 | 想一下… / 正在整理… |
| 查好了 | 弯成笑眼，带腮红 | 轻轻弹一下 | 查好了 · 11 轮 · 引用 11 段 |
| 没查成 | × 眼 | 左右晃一下 | 没查成 · 知识系统暂时不可用 |
| 被停止 / 本会话次数用完 | 闭眼（两条横线） | 不动 | 已停止 / 这次没查 · 本会话的次数用完了 |

第二行用灰色小字写它接下的任务（问题摘要）。调研子 agent 同一张脸、换成青绿色，话换成"我来查一下… / 搜索「…」 / 查好了 · 搜了 5 次"。

**样式要有立体感（D14）。** 第一版画成了平面图形，被否了：太扁。立体感来自三样，全是 SVG 渐变，不加依赖：

- **球面的明暗**：径向渐变，左上受光、右下变暗，外加一圈暗角把轮廓收进去。
- **高光**：左上一块柔和高光加一个小亮点；底边一圈反光，把球"托"起来。
- **投影**：眼睛是带反光的深色珠子，下面各有一小片投影；小球脚下有一片落地投影。

三种画法都做了出来，放在同一个样例页里并排，选一个：

| | 画法 | 特点 |
|---|---|---|
| A | 光面弹珠 | 强高光、深暗角。最抢眼，也最亮 |
| B（推荐） | 软糖小球 | 柔和的明暗，底部有环境阴影和一圈反光。缩到 22px 仍然看得出是颗球，最耐看 |
| C | 果冻贴纸 | 圆角方块，底下露一截厚度。和圆形的工具图标区分度最大 |

动效三种画法完全一样，原样保留：

- 眨眼用纵向缩放，每个实例的动画相位错开——多个子 agent 同时跑时不会整齐划一地眨。
- 查好时轻轻弹一下，没查成时左右晃一下；落地投影不跟着动，所以它画在动画组的外面。
- 尺寸：收起时 22px，展开后的标题 32px；手机上不变。
- 系统开了"减少动态效果"时不动画，只保留静态眼形。
- 进行中，行上始终显示"已用时 N 秒"，结束后变成"用时 N 秒"。不设超时以后，这是用户判断"它还活着"的依据。

实现上多一条：渐变定义在一份共享的 `<defs>` 里（每种画法、每种色调各一份，挂在页面上一次），每个吉祥物实例只引用它的 id。不能让每个实例自带 `<defs>`——同一页有十几个吉祥物时，同名 id 会互相覆盖，体积也白涨。

可以打开看的样例：`/tmp/folio-subagent-probe/mascot-preview.html`（浏览器直接打开；三种画法并排、六种状态、放进时间线的一行、手机宽度、深色主题；顶上的按钮切换画法和状态）。

## 4. 数据契约

### 4.1 WS 帧（agent-server → 浏览器）

| 帧 | 载荷 | 何时发 |
|---|---|---|
| `subagent.started` | `{id, name, task}` | 父模型发起调用，与 `tool_call.started` 同时。`id` 是父侧工具调用 id；`name` 是给机器用的名字，界面不显示 |
| `subagent.progress` | `{id, step}` 或 `{id, phase}` | `step`：一条步骤的新增或更新，带 `id` 时更新那条已有步骤，不带 `id` 时追加。`phase`：`thinking` / `writing`，只用来换行上的那句话 |
| `subagent.done` | 一条完整记录（§4.2 的 `subagent` 对象） | 工具返回时。`status` 取 done / failed / cancelled / rejected（没有超时，所以没有 timeout） |
| `message.done` | 原有字段 + `citations?` | 最终回答完成。`citations` 是正文里引用到的引用对象 |

步骤的形状：

| 字段 | 说明 |
|---|---|
| `id` | 工具步骤用工具调用的 id，进度事件和完成事件靠它找到同一条步骤。旁白没有 `id` |
| `kind` | `tool`（子 agent 内部的一次工具调用）或 `note`（中间轮的旁白，例如"我先查两份合同的付款章节"） |
| `name` | 原始工具名：知识子 agent 是 AKS 的工具名（`search_knowledge_base`、`grep_chunks` 等），调研子 agent 是首页的工具名。由前端翻译成中文 |
| `status` | `running` 或 `done` |
| `stage` | 检索 / 读图进度（`planning`、`searching`、`reranking`、`loading_images`），挂在对应的那条工具步骤上 |
| `time_ms`、`args`、`result_brief`、`items_added` | 工具完成时补上，前端据此写一行摘要 |
| `text` | 仅旁白有：旁白正文 |

进度挂在工具步骤上而不是挂在整行上，和知识库对话界面的做法一致：多个工具并行时，各自的进度不会串。

> **实现注记（12-08 晚，D22–D26）**：上表是同步版的样子。改成后台执行后，`subagent.done` 不再在"工具返回时"发，而是后台任务结束时异步发（可以晚于派发轮的 `turn.done` 很久）；所有帧多了 `session_id`，`subagent.started` 多了 `started_at`，`subagent.done` 的 `status` 多了 `cancelled`、失败时多带 `error`。另外新增 `turn.started`、`session.state` 两个下行帧和 `session.subscribe`、`subagent.stop` 两个上行帧。现行帧表以 `docs/ws-protocol.md` 为准，机制见 §9.7。

### 4.2 落库（Mongo，无表结构变更）

```
agent_message（assistant 行）
├── citations: [引用对象…]                      # 新增
└── tool_calls[i]
    ├── id, name, arguments, result_brief, time_ms     # 现有
    └── subagent:                                # 新增；仅子 agent 工具有
        ├── name, status, question               # name 是首页侧的工具名（ask_knowledge_agent 等）
        ├── steps: [{id?, kind, name?, status, stage?, time_ms?, args?, result_brief?, items_added?, text?}]
        ├── answer                               # 子 agent 的回答原文
        ├── citations: [引用对象…]               # 编号已重排；调研子 agent 没有
        └── stats: {rounds, tool_calls, time_ms, tokens}
```

**字段名与 `subagent.done` 帧、前端类型逐一相同。** 引用对象是 AKS 产出的原样（只改了 `alias`），在落库模型里用 `Dict` 透传，不拆字段。`phase` 是瞬时状态，不落库。

`db/mongodb/models/agent_message.py` 里 `ToolCallEntry` 现在是 `extra="ignore"`，多出来的字段会被**静默丢弃**。所以 `SubagentStepEntry`、`SubagentRecordEntry` 必须显式声明每个字段。

### 4.3 AKS 接口

```
POST /api/chat/turns
Authorization: Bearer <用户 JWT>
Content-Type: application/json

{
  "query": "对比 A、B 两份供应商合同的付款条款",
  "knowledge_base_ids": [],          // 可选；空 = 用户全部可读的知识库
  "folder_id": null,                 // 可选
  "model": null,                     // 可选；null = 服务端配置的默认模型（config.toml [chat] headless_model_preset 指的角色在当前网关下的模型）
  "thinking_level": null             // 可选；null = 该模型在知识库界面的默认档位
}

→ 200 text/event-stream
event: phase
data: {"value": "thinking"}

event: note
data: {"text": "我先分别查两份合同的付款章节，再做对比。"}

event: tool_call.started
data: {"index": 0, "id": "call_1", "name": "search_knowledge_base"}

event: retrieval.progress
data: {"stage": "searching", "tool_call_id": "call_1"}

event: tool_call.completed
data: {"id": "call_1", "name": "search_knowledge_base", "args": {"query_text": "…"},
       "result_brief": "…（截到前 300 字）", "items_added": 8, "time_ms": 1900}

event: result
data: {"answer": "…[c1]…", "citations": […],
       "stats": {"rounds": 3, "tool_calls": 5, "time_ms": 9400},
       "usage": {"prompt_tokens": …, "completion_tokens": …, "total_tokens": …, "cached_tokens": …}}
```

约定：

- **流里只有八种事件。** `retrieval.progress`、`tool.progress`、`tool_call.started`、`tool_call.completed`、`error` 是 AKS 现有帧，按白名单取字段后发出；其余现有事件不下发（逐字流、`tool_round.done`、`turn.done`、`session.ready`）。`note`、`phase` 和 `result` 是这个接口自己合成的。
- **`result_brief` 截到前 300 字。** AKS 的这个字段是工具输出的全文；检索工具另带的 `retrieval_chunks` 大字段不下发。首页一行步骤只需要够写摘要。
- **`note` 是中间轮的旁白。** 服务内部累积 `content.delta`，一段正文后面只要还有步骤事件，就作为 `note` 发出。最后一轮的正文是最终回答，只在 `result` 里。
- **`phase` 每轮最多两次。** 这一轮的第一个思考增量报 `thinking`，第一个正文增量报 `writing`；之后来了步骤事件就清零，下一轮重新报。
- **逐字流不下发**：`thinking.delta`、`content.delta`、`tool_call.args_delta`。
- 回答正文只在 `result` 里出现一次，agent-server 不需要自己拼接增量。
- 收到第一个 `error` 即结束流，后面不再有 `result`。
- 鉴权沿用 `get_current_user_id`，没有新的鉴权机制；知识库的按人可见由 AKS 现有判权保证（建会话时校验知识库可读、文件夹归属）。
- 请求里没有轮数上限和超时参数（D11）：AKS 的对话主循环本来就不设轮数上限，时长也不设，只有客户端断开才会停。
- **模型**（12-08，D20）：请求带 `model` 时用请求的；没带用 AKS `config.toml [chat] headless_model_preset` 指的角色（`headless`）在当前网关下的模型——ModelNexus 档案是 `openai/deepseek/deepseek-v4.1-flash`，LiteLLM 档案是 `litellm_proxy/deepseek-v4-flash`（12-11 起按角色名配置，各环境代码相同；此前是写死模型 id 的 `headless_model`）。请求里带的、或角色解析出的模型不在 `/api/chat/models` 清单里时退回 `agent_model_preset` 并打警告——对话照常能跑。思考档位：请求 > 该模型的默认档位 > `off`。agent-server 目前只发 `query`。

### 4.4 给父模型的工具结果

`ask_knowledge_agent` 返回给父模型的文本：

```
<知识子 agent 的回答原文，[cN] 已重排>

【来源】
[c1] FRT075-33F.pdf · 第 4 页 · 4.2 付款条款
[c4] …

引用了上面的资料时，在对应位置原样保留它的 [cN] 标记。
```

> **实现注记（12-08 晚，D22–D24）**：上面这段是同步版的工具结果，现在是**后台任务结束时**唤醒轮拿到的"系统通知"正文（格式不变，外面包一层 `[系统通知：以下后台任务已结束…]`）。派发当下回给父模型的只是一句句柄：`已将任务派发给知识子 agent在后台执行（task_id=…），完成后系统会自动把结果通知回本对话…请不要等待或编造尚未返回的结果…`。

## 5. 关键流程

### 5.1 一次调用的完整时序

下面是开发环境里真实跑出来的一轮。问题是"FastSegFormer 的网络结构有什么特点？和 SegFormer 相比主要改了什么？"，库里只有这一篇 PDF。AKS 一共发了 40 多个事件，首页这边是这样一个过程：

| 时刻 | AKS 发出 | agent-server 做什么 | 首页界面 |
|---|---|---|---|
| 0.4 秒 | `session.ready` | 不转发 | 吉祥物出现："我来查一下…"，已用时开始计时 |
| 0.4–1.5 秒 | 思考和正文的逐字流 | 报 `phase: thinking`、`phase: writing` | "想一下…" → "正在整理…" |
| 1.49 秒 | `tool_call.started {search_knowledge_base}` | 新增一条步骤（running） | "检索「FastSegFormer 网络结构特点 SegFormer 改进」" |
| 1.55 / 1.96 秒 | `retrieval.progress searching / reranking` | 写到那条步骤的 `stage` | 步骤下方"多路召回中…"，然后"精排结果中…" |
| 2.80 秒 | `tool_call.completed {items_added: 10}` | 步骤置 done | "… · 10 段 · 1.2 秒" |
| 3.6–5.2 秒 | `read_chunks`、`grep_chunks` 各一次 | 各一条步骤 | 步骤列表逐行增加 |
| 5.2 秒之后 | 第 3 轮开始前有一段正文 | 作为 `note` 发出 | 列表里出现一行旁白："这些片段主要讲了性能表现，但没有详细展开网络结构的具体改动。让我进一步搜索更具体的架构信息。" |
| … | 一共 10 次工具调用、4 段旁白 | | 10 条步骤、4 行旁白 |
| 14.5–26.6 秒 | 最后一步之后 12 秒没有步骤事件 | 报 `phase: thinking`、`phase: writing` | "想一下…" → "正在整理…"，计时走到 26 秒 |
| 26.6 秒 | `result` | 登记并重排 11 条引用；发 `subagent.done` | 笑眼："查好了 · 11 轮 · 引用 11 段 · 用时 27 秒" |
| 之后 | （父模型写最终回答） | 流式转发；结束时解析引用 | 正文流出，`[cN]` 渲染成 chip |

- agent-server 只搬运和记账，不生成给人看的文字。阶段名（`planning / searching / reranking`，出自 AKS 的 `retrieve_service.py`）和工具名原样进步骤，中文由 web 翻译。
- `tool.progress`（目前只有读图工具在用，如 `loading_images`）和 `retrieval.progress` 走同一条路，更新到对应工具步骤的 `stage`。
- 这一轮 AKS 侧的用量：11 轮、约 12 万 token。

> **实现注记（12-08 晚，D22）**：上表是同步版的时序——父模型一直等到 `result` 才写最终回答。现在 `tool_call.started` 之后父模型当场拿到句柄、本轮立即收尾（输入框解锁），表中"0.4–26.6 秒"的全部过程都发生在后台；`result` 到达后再单独起一轮唤醒主模型汇报。真实数据见 §9.7。

### 5.2 引用编号

- AKS 的编号是它自己会话内的，每次调用都从 c1 开始。首页按**会话**维护一个连续计数器：第一次调用带回的 c1–c5 不变；第二次带回的 c1–c4 改写成 c6–c9，回答文本里的标记和引用对象的 `alias` 一起改。
- 最终回答产生后，agent-server 扫描正文里的 `[cN]`，取出对应引用，随 `message.done` 下发并落库。
- **兜底**：正文里一个标记都没有、但本轮子 agent 带回了引用时，把本轮全部引用下发；前端在回答下方显示"参考来源"。
- 进程重启后，从该会话已落库的助手行重建计数器，编号不回退。
- 展开的那一块里，知识子 agent 的回答原文用的是重排后的同一套编号，和主回答一致。
- **清洗在重排之前**（12-08，D21）：知识系统的模型偶尔把章节 / 文档的导航编号当引用号写进回答（`[s18]`、`[d2]`），或把片段号和章节号拼在一起（`[c14-s15]`）；前端只认 `[cN]`，会原样露出来。`drop_nav_marks` 先把 `[cN-sM]` 并成 `[cN]`、纯导航编号删掉（代码里的不动），再重排编号。
- 调研子 agent 不产生引用对象，不参与编号。

### 5.3 停止、失败、跑得久

| 情形 | agent-server | 界面 |
|---|---|---|
| 用户点停止 | 取消父任务，进行中的 AKS 请求随之断开，AKS 侧会话照常软删 | 吉祥物闭眼："已停止"；已收到的步骤保留；本轮不落库（沿用现有语义） |
| 子 agent 跑得久 | 不干预（D11、D13）：没有超时，等到它自己结束 | 吉祥物一直在；行上显示"想一下… / 正在整理…"和已用时 |
| AKS 不可用、5xx、接口不存在（未部署） | 转成文案回给父模型 | × 眼："没查成"；父模型如实告知 |
| AKS 发 `error` 帧 | 同上 | 同上 |
| 本会话额度用完 | 不发请求，直接回文案 | 闭眼："这次没查 · 本会话的次数用完了" |
| 同一轮并行两次调用 | 两份独立记录，引用编号连续 | 两行，两只吉祥物 |

> **实现注记（12-08 晚，D23 / D26）**：上表"用户点停止"一行已变——主对话框的停止只取消当前主回复，**不再连带停掉后台任务**；要停某个子 agent 得点它那一行（或输入框上方胶囊点开后的浮层）里的停止（`subagent.stop`），回 `cancelled`、不触发唤醒。断连、刷新同样不停后台任务。"AKS 不可用 / 发 error"两行：后台任务失败 → 记录带 `error` 文案 → 自动唤醒一轮如实汇报。"额度用完"不变：当场回 `rejected`，不起后台任务。

### 5.4 回放

刷新后 `GET /api/v1/sessions/{id}/messages` 返回 `tool_calls[].subagent` 和 `citations`，前端用同一套组件还原。旧消息没有这两个字段，按普通工具行渲染、没有引用，向后兼容。

> **实现注记（12-08 晚，D22–D24）**：后台化之后多了三件事——① 派发轮落库时子 agent 可能还在跑（`status: running`），结束时原子回写终态；回放接口会用内存里的实时状态叠加它② 进程重启后内存里没有对应任务时，残留的 `running` 在回放里降级成 `cancelled`，不留永远转圈的行 ③ 自动唤醒的汇报是单独一行 `assistant`（`trigger=subagent`），回放时前端把它画成独立的一块、不挂在任何用户气泡下面；它 `items` 开头那条系统通知 user item 不产生气泡。刷新 / 切会话时前端另发 `session.subscribe`，用 `session.state` 把仍在跑的任务实时接上。

### 5.5 护栏（对照架构方案 §7.2）

| §7 参数 | 本次怎么做 |
|---|---|
| `max_fanout_depth` = 1 | 结构保证：子 agent 一侧不存在 spawn 工具（调研子 agent 的工具白名单里没有） |
| `subagent_max_turns` = 8 | **两个子 agent 都不设**（D11、D13）。调研子 agent 要显式传一个很大的数，否则 SDK 默认 10 轮（见附录） |
| `max_subagents_per_session` = 10 | `guardrails.admit()`，会话级计数（内存，进程重启清零），两种子 agent 合计 |
| `max_concurrent_subagents` = 3 | 进程级信号量，超出的排队 |
| 单次超时 | **两个子 agent 都不设**（D11、D13） |
| 预算层（token 账本） | **不在本次**。知识子 agent 的用量记在 `stats.tokens`，BudgetLedger 落地时直接取用 |

## 6. 实施顺序与验收

**顺序**（每步可独立叫停）：

1. **AKS**：接口、`skip_title`、测试。向后兼容，可以先发。
2. **agent-server**：引用登记 → 落库模型 → bridge 与 guardrails → 知识子 agent 执行器 → 调研子 agent 执行器 → `run_turn` 接线（同一笔里下掉 `kb_retrieval`）→ 协议文档 → 单测。
3. **web**：类型与 hook → 吉祥物和那一行 → 两份副本（chip 渲染、AKS 工具展示）→ 手机端适配。
4. 三端联调。

**单测范围**

| 仓库 | 覆盖 |
|---|---|
| agent-server | `test/unit/test_subagent_steps.py`：`steps.py` 纯函数；`test_subagent_citations.py`：重排、解析、重启重建；`test_subagent_bridge.py`：帧与记录；`test_subagent_guardrails.py`：额度、并发、文案；`test_subagent_knowledge_client.py`：SSE 解析（`httpx.MockTransport`）；`test_subagent_local.py`：profile → Agent 的装配、工具白名单、轮数确实不设上限（`as_tool` 拿到的是 `NO_LIMIT`，防止以后被改回 SDK 默认的 10 轮）、子循环的工具调用报成步骤；`test_subagent_wiring.py`：`run_turn` 接线（假执行器，做法同 `test_external_tools.py`） |
| AKS | `test/service/chat/test_headless_turn.py`：会话参数、事件白名单、旁白的判定（`tool_call.started` 早于 `message.done`；最后一轮的正文不发出）、阶段提示每轮最多两次、出错即收尾、结果汇总、客户端断开后会话仍被隐藏 |

吉祥物没有单测，靠样例页和联调时人工看。

**联调验收清单**

- 纯知识库问题：吉祥物出现，步骤列表逐行增加，完成后有摘要，主回答有内联引用；点 chip 能打开原文档并定位；悬浮有预览。
- 两个子 agent 各跑一轮 60 秒以上的：连接不断，已用时一直在走，最后能出结果。
- 调研子 agent：步骤里能看到每次搜索，结束后有归纳结果。
- 首页的工具清单里不再有 `kb_retrieval`；以前带 `kb_retrieval` 调用的旧会话回放正常。
- 同一轮并行两问：两行，引用编号连续。
- 父模型没保留标记：回答下方出现"参考来源"。
- 停止、AKS 关闭：两种状态的眼形和文案都正确，父模型如实告知。
- 刷新后回放与实时一致。
- 宽度 ≤ 640px：一行、步骤列表、chip 都正常；系统开了"减少动态效果"时吉祥物是静态的。吉祥物在 22px 下看得出是立体的（球面的明暗和投影），不是平面圆点。
- 用户的知识库对话列表里不出现子 agent 的会话。
- 知识库对话页面没有任何变化（回归一遍，确认 D9 没碰到它）。

## 7. 风险、未决与给审查者的问题

### 7.1 吉祥物用哪种立体画法

**已定：B「软糖小球」**（D15，2026-12-08 确认）。三种画法（A 光面弹珠、B 软糖小球、C 果冻贴纸）动效完全一样；以后想换，只改 `components/agent/subagent/SubagentMascot.tsx` 里的 `FACES` / `TONES`。

### 7.2 风险

| 风险 | 对策 |
|---|---|
| 父模型转述时改写结论或丢了标记 | 工具结果里明确要求保留标记；兜底"参考来源"；系统提示词写明"子 agent 已完整回答时直接采用其结论" |
| 两个子 agent 都不设轮数上限和超时 → 一轮可能很长，单次花费没有上限 | 真实样本：知识子 agent 27 秒、约 12 万 token。兜底的有两样：停止按钮、会话额度（默认 10 次）。行上的阶段提示和已用时让用户看得出它还活着。上线后按真实耗时和用量再议，必要时把预算账本（BudgetLedger）提前 |
| 长时间没有事件，浏览器到 agent-server 的连接被中间层按空闲掐断 | 样本里最长静默 12 秒，更难的问题会更久。联调时在 prd 的 nginx 下专门跑一轮长的；需要的话 agent-server 在一轮进行中每 20 秒发一个心跳帧 |
| 知识子 agent 的回答开头带过场话 | 真实样本的开头是"现在我已经收集了足够的信息来回答这个问题。让我整理一下："。展开区的"回答原文"照实显示（和知识库对话界面一样）；给父模型的工具结果里注明"只采用结论" |
| 每次调用都写一个 AKS 会话，写入量上升 | 软删后数据仍在库里；量大时再做真正的"不落库"模式 |
| 两份副本会漂移 | 知识库那边改了措辞，首页不会跟着变。这是 D9 接受的代价；副本文件头写了来源，改一处时能看到另一处 |
| 调研子 agent 打转 | 不设轮数和超时（D13），只能靠停止按钮和会话额度兜底。知识系统内部还有上下文预算收缩，调研子 agent 没有，只靠提示词要求它"查不到就如实说"——上线后要专门看它的真实轮数。它的工具里没有 spawn，深度是 1 |
| 知识库对话的默认提示词是为对话界面设计的 | 第一版沿用，因为引用标记的规则在里面，不能覆盖；需要时再加"追加指令"的口子 |
| SDK 还是 0.x | 子 agent 装配收敛在 `src/subagent/`，升级只改那里；探针脚本可做回归 |
| 工作区里已有未提交的大改动（MCP 网关涉及四个仓库） | 建议先提交那一批再动工，避免两次改动混在一起 |

### 7.3 不在本次范围

token 预算账本（BudgetLedger）；模型自定义子 agent（第二阶段）；用户 DIY 子 agent（M3）；"查看完整过程"跳到知识库对话；技能接入。

## 8. 专题：现有的 `kb_retrieval` 是什么、为什么下掉

### 8.1 它是什么

`kb_retrieval` 是随平台 v2 一起提交的（`5e6379f`，10 月 22 日；文件头写的日期是 10 月 3 日），架构方案里三个内置工具之一。它做一件事：替首页模型从知识库里捞几段相关文字。

- 调的是 AKS 的 `POST /api/knowledge/retrieve`（"智能检索"：路由规划 → 多路召回 → 精排），一次调用，`top_k=8`，带用户 JWT，所以只能搜到用户自己有权限的库。
- 每段只留分数和正文的前 600 字，拼成 `[1] (score=0.902) …` 这样的文本交给首页模型。文档名、章节、页码、片段 id 全部丢掉。
- 系统提示词对它的要求是："用户资料相关问题用 kb_retrieval 检索知识库"。
- 读完这几段、写回答的是首页模型自己。它不会再查一次，看不到图，也说不出出处。

一句话：它让首页模型能"看一眼"知识库，不是"知识系统替你回答"。在子 agent 出现之前，这是首页触达知识库的唯一途径。

### 8.2 同一个问题的真实对照

开发环境，12-07。问题和 §5.1 相同，两条路各跑一次：

| | `kb_retrieval` | 知识子 agent（AKS 的知识库对话） |
|---|---|---|
| 耗时 | 1.4 秒（冷启动那次 4.8 秒） | 26.7 秒 |
| 过程 | 1 次检索 | 11 轮、10 次工具调用（检索 2、读片段 4、全文搜 4） |
| 带回什么 | 8 段文字，共 2688 字符 | 2280 字的回答（6 点改进 + 一张对比表）+ 11 条引用 |
| 具体是什么 | 排第一、第二的是两句没头没尾的残句（"Performance of FastSegFormer and related works." / "provides advantages in terms of…"）；第 5 条是图片占位符"[图片] Fig. 3. Architecture of the FastSegFormer model"；第 8 条是作者和单位 | 每条引用带文件名、页码、章节，如"FastSegFormer.pdf · 第 3 页 · 2.3.2. Feature extraction" |
| 能不能回答这个问题 | 不能直接回答：8 段里没有一段讲"和 SegFormer 比改了什么"，讲结构的正好是那张看不见的图 | 能：主干换成 EfficientFormerV2 / PoolFormer、MSP 替代 PPM、图像重建分支、多分辨率蒸馏……每一点都标了出处 |
| 花费 | 2688 字符进首页模型的上下文 | AKS 侧约 12 万 token |

最说明问题的是知识系统自己在第 3 轮说的一句话（在首页会显示成一行旁白）：

> 这些片段主要讲了性能表现，但没有详细展开网络结构的具体改动。让我进一步搜索更具体的架构信息。

它看到的正是 `kb_retrieval` 带回来的那种首轮结果。区别是它能接着查，`kb_retrieval` 不能。

### 8.3 结论：下掉（D12，12-07 定）

看过上面的对照后定的：`kb_retrieval` 从首页下掉，整份删除。以后首页查知识库只有知识子 agent 这一条路，引用的行为是一致的。删除清单见 §3.3。

- 代价是简单问题变慢（1 秒变成二十几秒），而且少了一条备路。慢靠吉祥物、阶段提示和已用时缓解；备路的问题靠"先发 AKS 再发 agent-server"的顺序避免。
- 如果以后觉得简单问题太慢，做法是在子 agent 这个工具里加一个"快问快答"档（AKS 侧少跑几轮），不是恢复一个和它重叠的父级工具。

## 9. 实现记录（2026-12-07）

三个仓库都已在 `dev` 工作区完成，**未提交**。

### 9.1 各仓库改了什么

| 仓库 | 新增 | 修改 |
|---|---|---|
| AKS | `api/routers/chat/turns.py`、`api/schemas/chat/turn.py`、`src/service/chat/headless_turn_service.py`、`test/service/chat/test_headless_turn.py` | `api/routers/chat/__init__.py`、`api/schemas/chat/__init__.py`、`src/service/chat/types.py`（`skip_title`）、`chat_service.py`（:1437 一行）、`config/config.toml`（12-08：`[chat] headless_model`；12-11 改为 `[chat] headless_model_preset`，模型挪到两个网关档案的 `[presets.headless]`）、`src/client/llm/client.py`（12-11：`resolve_preset_model`） |
| agent-server | `src/subagent/`（`profile` `guardrails` `bridge` `runner` `local` + `knowledge/`（`client` `steps` `runner`））、`src/runtime/citations.py`（12-08：`drop_nav_marks`）、`src/utils/http_env.py`、`test/unit/test_subagent_*.py` 七个文件 | `agent_loop.py`、`ws_protocol.py`、`ws/chat.py`、`v1/sessions.py`、`config_manager.py`、`config.toml`、Mongo 模型与仓库、`registry.py`、`external.py`、`test_external_tools.py`（工具清单的断言）、注释若干；删除 `src/tools/builtin/kb_retrieval.py` |
| web | `lib/agent-subagent.ts`、`lib/agent-flow.ts`（12-08：一轮的段与分块）、`components/agent/subagent/`（`SubagentMascot` `SubagentRow` `SubagentSteps` `SubagentAnswer` `knowledgeToolDisplay` `citationChips`）、`components/agent/CitationSources.tsx` | `lib/agent-chat-types.ts`、`lib/hooks/useAgentChat.ts`、`components/agent/AgentChatPanel.tsx`、`AgentMarkdown.tsx`、`app/globals.css` |

`components/knowledge/`、`lib/chat-types.ts`、`useKnowledgeChat.ts` 没有被这次改动碰过（D9）。

### 9.2 与设计的出入（实现时定下来的，以代码为准）

| 设计里写的 | 实际 | 原因 |
|---|---|---|
| `SubagentRunner` 协议 + `build_subagent_tools(turn)` 返回名字表 | 没有单独的协议类；两个执行器都有 `make_tool(turn, profile)`，`build_subagent_tools()` 按 `profile.kind` 选执行器；判断"是不是子 agent 工具"用 `is_subagent_tool(name)` | 少一层间接 |
| `SubagentProfile(name, kind, tool_name, description)` | 另有 `label`、`arg_name`、`arg_description` | 工具的入参名和失败文案里的称呼只来自 profile（单一来源） |
| `frame_to_update()` | `frame_to_step()` | 名字直白些 |
| `tool_output` 时调 `bridge.finish()` | 执行器结束时调 `finish()`，`run_turn` 在 `tool_output` 时 `bridge.take()` 取走 | 总耗时按"父模型发起调用的时刻"算，由桥统一算；执行器只给自己的统计 |
| 最终回答产生后解析引用 | `message.done` 攥一拍再发：消息到齐时先不发，等下一条消息或工具调用到来、或者流结束。中间的消息只带正文里引用到的；只有最后一条带兜底（"参考来源"） | 消息到齐时看不出它是不是本轮最后一条 |
| `list_citations` 取助手行的引用 | 两处都取：各次子 agent 记录里的全部引用 + 各行正文的引用 | 正文只引用了一部分时，行上的引用不全，进程重启后重建会漏编号 |
| —（设计里没有） | 回放接口里子 agent 记录去掉空字段 | 落库模型会把没用的字段补成 `null`，和实时帧不同形 |
| —（设计里没有） | 工具耗时改按**真正执行的时长**计（`agent_loop._ToolTimings`，走 SDK 的 `RunHooks.on_tool_start / on_tool_end`） | SDK 等同一批并行工具全部跑完才一起报结果，按"调用事件 → 结果事件"算会把快工具拖成慢工具的时长。实测：和知识子 agent 并行的"附件清单"显示 33.3 秒，实际 94 毫秒；轮次摘要再把它们相加，40 秒的一轮显示成 67.5 秒 |
| AKS 的进度事件在 `message.done` 之后 | 在之前（AKS 自己的顺序） | 编排逐事件处理，不受影响 |
| —（设计里没有） | AKS 多一段防御：事件流迭代抛异常 → `error(chat_stream)` | 让"鉴权后所有失败都以 error 帧表达"对未预期的异常也成立 |
| §3.5 只列了三个新 case | web 另外接了三处：`message.done` 的 `citations`；`tool_call.started` 按 id 去重（防和 `subagent.started` 出现双行）；流式阶段先用本轮子 agent 记录里的引用渲染 chip | 不接的话实时轮的引用进不来；流式输出期间 `[cN]` 会先是裸文本 |
| 调研子 agent 的消息 | 子循环的最后一条消息是结论（工具返回值），不进步骤；后面还有工具调用的中间消息才作为旁白 | 和知识子 agent 的"旁白"判定一致 |
| —（设计里没有；12-08 用户提出，D16） | 一轮改成**按发生顺序**显示。助手的每条文字消息也是一个段（`kind: "text"`），和思考、工具段一起按顺序排；连续的思考 / 工具段连成一段可折叠的轨道，文字画在它实际发生的位置，最后一条文字才是最终回答（`UiAgentMessage.text` 就是它） | 原来是一条轨道在上、所有正文拼成一坨在下：模型在调子 agent 之前说的那句（"我先查一下…"）被拼到了最终回答的开头。段与分块的规则都写在 `lib/agent-flow.ts` 的文件头 |
| （同上，实现时定的） | 不是最终回答的那些文字（旁白）用二级文字色弱化，不带操作栏。流式里它刚出现时还看不出是不是最终回答，先按回答样式出，工具一调用再过渡成弱化色 | 让人一眼分得清"过程里说的话"和"结论"。**想和回答同色，只改 `ChatTurnBlock` 里旁白那一处的类名** |
| （同上） | 回放接口的 `segments` 多下发 `text` 段：`{"kind":"text","id":"msg-<items 里的序号>","text":…}`；最后一条只打 `"final": true`，不重复下发正文（和行上的 `content` 相同）。旧会话不用迁移——本来就是从已落库的 items 派生的 | 同上 |
| （同上） | `text` 段的 id 用 items 里的序号，不用 item 自带的 id | SDK 给 chat completions 的消息项补的 id 是同一个占位符 `__fake_id__`：实测一轮里两段旁白的 id 相同，前端拿它当 key 会撞 |
| （同上，验证时发现） | 流桥（`agent_loop._StreamBridge`）把 `ResponseReasoningTextDeltaEvent` 也转成 `thinking.delta`，原来只认 `ResponseReasoningSummaryTextDeltaEvent` | SDK 的思考增量有两种事件。默认模型 `deepseek/deepseek-v4.1-flash` 走的是后一种（实测一轮 25 个 `ResponseReasoningTextDeltaEvent`）：原来实时没有思考帧，`thinking` 和 `thinking_ms` 也不落库，只有刷新后的回放里才看得到思考 |
| （同上，验证时发现） | web 的思考耗时改成"首个思考增量 → 首个正文 / 工具增量"（`lib/agent-flow.ts` 的 `withThinkingMs`） | 原来在 `message.done` 时才算：一轮里有多条消息时等于"首个思考增量 → 整轮结束"，再加上工具耗时就把时间重复计了。现在和回放行的 `thinking_ms` 是同一口径，实时与刷新后显示一致 |
| —（12-08 用户提出，D17） | 子 agent 的调用在分块时单独成块（`AgentFlowBlock` 的 `kind: "subagent"`），画在轨道外面它实际发生的位置；推理轨道里只剩思考和普通工具，折叠头的"工具调用"次数也不再把它算进去。原来它是轨道里的一行，回答一开始输出就跟着轨道一起折叠，不点开看不到 | 用户原话：子 agent 单独露在外面，永远不被折叠，具体内容默认折叠、可展开 |
| （同上） | `SubagentRow` 的具体内容（步骤、回答原文、失败原因）在任何状态下都默认收起：有步骤就能展开，进行中、已停止、已完成一样；失败是"展开 · 看原因"，额度用完没有切换 | 原来进行中和已停止时步骤是直接铺在行下面的，只有完成后才收起 |
| （同上，顺带） | 步骤摘要遇到模型给的参数不是合法 JSON（AKS 存成只有 `_raw` 一个键的残片）时显示"参数不完整" | 实测 `read_image_chunks` 遇到过一次，原来把 `{"chunk_ids": }` 这段残缺原文直接甩在步骤里 |
| —（12-08 用户确认，D20） | 知识子 agent 默认用 `deepseek-v4.1-flash`。默认值配在 AKS（`[chat] headless_model_preset`，12-11 起；此前是写死模型 id 的 `headless_model`）而不是 agent-server：模型名归 AKS 管，agent-server 继续只发 `query`；请求想指定时带 `model` | 用户发现首页的回答里有一串渲染不了的 `[sN]`，直接在知识库界面问却没有。对照实验（§9.6）定到模型：子 agent 走的是 AKS 后台默认档 `qwen3.7-flash`，它调 `skeleton` 后约六成会把章节编号写成 `[sN]`；界面默认的 `deepseek-v4.1-flash` 同样调 `skeleton` 但不这样。只开思考不够 |
| （同上，D21） | agent-server 收到回答先 `drop_nav_marks` 清洗，再重排引用编号 | 换模型只是把概率降下来；清洗才保证首页不露这类标记 |

### 9.3 验证结果

全部在本地 dev 栈上做的（`folio-dev-aks` / `folio-dev-agent` / `folio-dev-web`）。

**单测**

| 仓库 | 结果 |
|---|---|
| agent-server | `test/unit`：163 passed / 1 skipped（子 agent 七个文件 + 外部工具；12-08 加了回放文字段、流桥两种思考增量两个用例，晚间又加了 `drop_nav_marks` 的 13 组参数、重排顺序、执行器清洗共 15 个用例） |
| AKS | `test_headless_turn.py`：11 / 11（脚本式运行；仓库 venv 里没有 pytest；12-08 加了默认模型、请求覆盖、清单外兜底、`_model_info` 四个） |
| web | `npx tsc --noEmit` 通过；容器编译无报错 |

单测抓到三个真 bug，都在新代码里，已修：① SSE 解析器把事件名丢了（`result` 帧被当成普通事件交给回调，最后报"没有给出结果"）；② 进度帧里带的是活引用，步骤后续更新时"已发出"的帧会跟着变；③ 工具真实耗时 0 毫秒时被当成"没记到"，退回了被拖长的值。

**真实链路**（问题是"FastSegFormer 的网络结构有什么特点？和 SegFormer 相比主要改了什么？"）

| 场景 | 结果 |
|---|---|
| 直接调 AKS 的 `POST /api/chat/turns` | 59.6 秒；5 轮、6 次工具、7 条引用、47,077 token；八种事件齐全，`tool_call.completed` 只带白名单字段 |
| 首页 → 知识子 agent（首轮） | 整轮 40.3 秒；子 agent 33.8 秒、7 轮、7 次工具、9 条引用、61,110 token；父模型自己只用 9,757 token。帧序：`tool_call.started → subagent.started → subagent.progress ×22 → subagent.done → tool_call.completed → message.done（citations）→ turn.done` |
| 同一会话追问，父模型一轮里先后调两次 | 65.8 秒和 111.0 秒两次都跑完，没有被打断；引用编号跨轮接着排（上一轮到 c9，这一轮到 c22） |
| 并行调用 | 真实链路里是"知识子 agent + 附件清单"并行；两次子 agent 并行只有单测覆盖 |
| 调研子 agent | 本地没配 `TAVILY_API_KEY`，走的是"搜索不可用"分支：子 agent 如实上报没查成，父模型明确告诉用户"本轮联网检索不可用"并只凭已有知识作答。**带真实搜索的路径只有假网关单测覆盖** |
| 回放 | 三轮都带 `tool_calls[].subagent` 和 `citations`，普通工具的 `subagent` 为空 |

**界面**（用一个独立的无头浏览器看的，没有碰你内置浏览器里的登录态；下表是 12-07 的结果——12-08 起子 agent 行露在轨道外面、步骤默认收起，以本节后面「显示顺序」「子 agent 行露在外面」两段为准）

| 场景 | 结果 |
|---|---|
| 回放，1280px 和 390px | 4 只吉祥物、4 个"展开 · N 个步骤"、状态句（"查好了 · 7 轮 · 引用 9 段""查好了 · 搜了 4 次"）；展开后是步骤列表和回答原文；390px 下任务单行截断、步骤自动换行、没有横向溢出；页面文本里没有泄漏工具名 |
| 实时一轮 | 推理阶段轨道自动展开；吉祥物状态随阶段变（我来查一下… → 想一下… → 正在整理…），"已用时"每秒在走，步骤逐条滚出；流式输出期间正文里的 `[cN]` 已经是 chip |
| 运行中点停止 | 吉祥物闭眼、"已停止 · 用时 13 秒"，已收到的 7 个步骤原地保留，状态回到"就绪" |

全程页面零报错。

**显示顺序**（12-08，改完 D16 之后重新跑的；独立无头浏览器，没有碰用户内置浏览器里的登录态）

问题是"我需要 FastSegFormer 的网络结构。请先用一句话说明你打算去哪查，然后只查一次知识库，最后用三句话给我结论。"，390px。下表是页内逐次记下的结构变化（自上而下的块）：

| 时刻 | 页面结构 |
|---|---|
| +0.5 秒 | 轨道（展开）「正在推理与生成…」+「正在思考…」 |
| +2.9 秒 | 轨道（展开），里面是思考行（思考实时流出） |
| +3.5 秒 | 轨道（折叠）「1 次思考 · 0.6s」→ **旁白**「我打算在您有权限的知识库中检索 FastSegFormer 相关的论文或技术文档…」→ 轨道（展开）「正在调用…」，里面是吉祥物行 |
| +95.1 秒 | 同上；吉祥物查完，轨道头回到「正在推理与生成…」 |
| +97.1 秒 | 第二段思考追加在吉祥物行后面 |
| +97.2 秒 | 轨道（折叠）「1 次工具调用 · 1 次思考 · 91.6s」→ **回答**（带引用 chip） |
| +97.9 秒 | 操作栏出现，结束 |

刷新后回放的结构和耗时与上表最后一行完全一致：接口下发 `thinking_ms=625.7`、`segments=[thinking, text(msg-1), tool, thinking, text(msg-5, final)]`。

另一轮里模型说了两句、调了两批工具，最后是：旁白 → 轨道「3 次工具调用 · 1 次思考 · 60.0s」→ 旁白 → 轨道「1 次工具调用 · 1 次思考 · 140.0s」→ 回答，实时与回放一致；1280px 和 390px 都没有横向溢出，控制台没有重复 key 的告警。没说话直接调工具的一轮是"轨道 → 回答"，纯文字的一轮是"轨道（思考）→ 回答"，都照常。

运行中点停止也重跑了：停止后是"轨道「1 次思考 · 0.8s」→ 旁白 → 轨道（吉祥物行「已停止 · 用时 4 秒」，已收到的步骤保留）"，页面无报错。**附件、MCP 工具这些路径在改顺序之后没有重跑。**

**子 agent 行露在外面**（12-08，D17 改完之后；同一个问题，独立无头浏览器）

| 状态 | 什么都没点时的结构（自上而下） |
|---|---|
| 运行中（+8.3 秒） | 轨道（折叠）「1 次思考」→ 旁白「我打算去你的知识库中检索与 FastSegFormer 相关…」→ **子 agent 行**「想一下… · 已用时 5 秒」+「展开 · 2 个步骤」 |
| 运行中点一下展开 | 子 agent 行下面列出步骤（检索「FastSegFormer 网络结构…」· 10 段 · 1.1 秒 / 读取「c1, c4」· 2 段…），切换变成「收起」；再点一下收起 |
| 结束后（+67.0 秒） | 轨道（折叠）「1 次思考」→ 旁白 → **子 agent 行**「查好了 · 12 轮 · 引用 8 段 · 用时 61 秒」+「展开 · 13 个步骤」→ 回答（带引用 chip）→ 操作栏 |
| 结束后点一下展开 | 13 个步骤 + 回答原文 |
| 刷新后的回放 | 和实时逐项一致（1280px 和 390px 都是）；把推理轨道也全部展开，里面只有思考行、没有子 agent 行 |
| 运行中点停止（390px） | 轨道（折叠）→ 旁白 → 子 agent 行「已停止」+「展开 · 2 个步骤」，点开能看到已收到的步骤 |

都没有横向溢出，页面零报错。

### 9.4 §6 验收清单对照

| 清单项 | 状态 |
|---|---|
| 纯知识库问题：吉祥物、步骤、摘要、内联引用 | 已验证。**点 chip 打开原文档、悬浮预览没有人工点过** |
| 60 秒以上的一轮 | 已验证（111 秒） |
| 调研子 agent：步骤里能看到每次搜索 | 步骤能看到；**真实搜索结果没验证**（本地没有 key） |
| 工具清单里没有 `kb_retrieval` | 已验证（单测 + 真实链路） |
| 旧会话里 `kb_retrieval` 的调用回放正常 | **没验证**。回放逻辑没动，web 里它的名字和图标映射保留 |
| 同一轮并行两问，编号连续 | 单测覆盖 |
| 父模型没保留标记 → "参考来源" | 单测覆盖；真实链路里没遇到这种情况 |
| 停止；AKS 不可用 | 停止已实测；AKS 不可用单测覆盖 |
| 刷新后回放与实时一致 | 已验证；12-08 改显示顺序后重新验证，连轨道头的耗时也一致 |
| ≤ 640px | 390px 已验证。"减少动态效果"下是静态的**没验证** |
| 知识库对话列表里不出现子 agent 的会话 | AKS 单测覆盖（流结束即软删）；**没有去列表里看** |
| 知识库对话页面没有变化 | `components/knowledge/` 的 diff 只有你自己的 MCP 网关改动 |
| prd 的 nginx 下跑一轮长的 | **没验证**（本地没有中间层） |

### 9.5 顺带发现、没有动的

1. **AKS 的回答里会混 `[dN]`、`[sN]`**（`chunk_alias_map` 里的文档 / 章节别名）。AKS 的引用对象只有片段级的 `cN`，知识库对话界面同样不会把它们渲染成 chip，首页照实显示原文。**12-08 起首页侧已清洗（D21），知识子 agent 也默认换成了不出这类标记的模型（D20）。** 根因没有动：AKS 自己的默认档 `qwen3.7-flash` 仍会产出这类标记，知识库对话界面里选到它会照样露出来；要根治得在 AKS 侧（提示词 + 落库前清洗）。
2. **AKS 的最终回答开头可能带过场话**（"好的，我已经收集到了足够的信息……"）。展开区的"回答原文"照实显示，和知识库对话界面一样。
3. **agent-server 的访问日志会把 WS 握手 URL 里的登录令牌整个打出来**（`WebSocket /api/v1/chat/ws?token=…`）。这是既有行为，和本次改动无关，但值得另行处理。
4. `turn.done` 里的 `rounds` 是按 item 的类型个数算的（恒不超过 2），不是真实轮数。既有行为。
5. **本地 dev 容器对仓库里任何 `.py` 的保存都会热重载，包括 `test/unit/` 下的测试文件**。重载的那一两秒里正在跑的一轮会被打断，浏览器随后自动重连。改 agent-server 的文件时要一次改完（这次验证时我分几次保存，触发了好几次重载）。

### 9.6 知识子 agent 换模型 + 清洗（2026-12-08，D20 / D21）

**起因**：用户在首页看到最终回答和子 agent 的回答里有一串渲染不了的 `[s15]`、`[s18]`，偶尔还有 `[c14-s15]`；直接在知识库界面问同一个问题没有。

**定位**：`s` 是章节的导航编号（`chunk_alias_map`）。AKS 的 `message.done.citations` 只带正文 `[cN]` 引用到的片段，没有章节的引用对象，所以 `[sN]` 渲染不了。它只在模型调用 `skeleton` 之后出现——`skeleton` 把每个章节的摘要连同 `[s18 L3 [leaf]] …` 这样的标签一起给模型，问"整体结构"时这些摘要正是主要来源。

子 agent 和界面直接问的差别在模型：子 agent 调 AKS 只发 `query`，AKS 用后台默认档（`fast` = `qwen/qwen3.7-flash`，思考关闭）；界面建会话时带用户选的 `model` 和 `thinking_level`，没选过是清单第一项 `deepseek-v4.1-flash`（默认思考 `high`）。本地 AKS 上同一个问题的对照：

| 模型 | 思考 | 是否调用 `skeleton` | 运行次数 | 出 `[sN]` / `[cN-sM]` 的次数 |
|---|---|---|---|---|
| `qwen3.7-flash`（原默认档） | 关或 medium | 是 | 17 | 10 |
| `qwen3.7-flash` | 关或 medium | 否 | 8 | 0 |
| `deepseek-v4.1-flash` | high | 是 | 2 | 0 |

**验证**（改完之后，都在本地 dev 栈上）：

| 场景 | 结果 |
|---|---|
| 直接调 AKS `POST /api/chat/turns`（请求只有 `query`，长短两个问题各一次） | 会话落的是 `model=openai/deepseek/deepseek-v4.1-flash`、`thinking_level=high`；两次都调了 `skeleton`，回答里 `s` / 复合标记都是 0，`[cN]` 33 和 32 个、引用 18 和 15 条；82.3 秒 / 64.8 秒，20.4 万 / 21.2 万 token（`qwen3.7-flash` 同类问题 7–17 万）。会话照常软删 |
| 首页整轮（"帮我查一下知识库里 FastSegFormer 的网络结构是怎样的？简单说一下就行。"，经 agent-server 的 WebSocket） | 整轮 55.0 秒。子 agent 48.9 秒、9 轮、13 次工具、14 个步骤、12 条引用、12.8 万 token；子 agent 的回答里 `s` / 复合 0 个、`[cN]` 21 个；回给父模型的工具结果 0 / 0；最终回答 0 / 0、`[cN]` 15 个。无 error 帧；测试会话已软删 |

单测抓到一个真 bug，已修：`drop_nav_marks` 第一版保护代码的写法用了不带捕获组的 `re.split`，会把回答里的代码整段删掉。

**没有验证 / 上线前要注意**：

- prd 走 litellm 档案，模型名和这里不同。12-11 起默认模型按角色名配置：AKS `config.toml [chat] headless_model_preset = "headless"`，两个档案各绑各的模型（ModelNexus `deepseek/deepseek-v4.1-flash`、LiteLLM `deepseek-v4-flash`），各环境代码相同，上线前不用再改 AKS 的配置（此前要把写死的 `headless_model` 改成 prd 那边的 id）。解析出的模型不在清单里时仍退回 `agent_model_preset` 并打 WARNING，不会不可用。
- "模型不在清单里退回默认档"只有单测（假清单）覆盖，没有在真实网关上配一个错的模型名试过。
- 清洗路径在真实链路里没有被触发（deepseek 这几次都没产出导航编号），只有单测覆盖。
- 知识库对话界面没有改：在那里选 `qwen3.7-flash`，并且它调了 `skeleton`，仍会出现同样的标记。
- deepseek 开思考 high 一共跑了 5 次（实验 2 次、改完后直接调 2 次、首页整轮里 1 次），都没有出现这类标记；样本不多。

### 9.7 子 agent 后台异步执行（2026-12-08 晚，D22–D26）

**起因**：用户反馈"子智能体并不能在后台执行，只要子智能体执行了，主对话就在卡住等"。实测（dev 库 `agent_message`，会话 `2d019c5e50584b6b`）：一次 `ask_knowledge_agent` 跑了 130.8 秒，这期间主对话被三层同步锁卡住——工具本身同步 `await`、WS 路由按"一连接一轮"互斥且断连即 `cancel()`、前端的 `busy` 锁输入框。上下文隔离本身符合预期（主轮 18,182 token，子 agent 内部 179,972 token 全部隔离在外），只改执行方式。

**做法**（对标 ZCode：派发即返回句柄、任务归会话、完成后唤醒）：

| 位置 | 改动 |
|---|---|
| `src/subagent/background.py`（新增） | `BackgroundSubagentManager`：`dispatch` 校验额度后 `create_task`，立刻返回句柄文本；并发名额在后台协程里占；结束（done / failed / cancelled）广播 `subagent.done`、原子回写 Mongo、把通知投进会话收件箱。`TurnPersistBarrier` 协调"派发轮落库 → 终态回写"的先后 |
| `src/runtime/session_runtime.py`（新增） | `SessionRuntime` + 进程级注册表：WS 订阅扇出（帧自动带 `session_id`）、主轮串行调度、收件箱 + 自动唤醒（忙则排队、合并）、用户发言抢占唤醒、会话删除 / 清空 / 应用关闭时统一取消 |
| `src/subagent/knowledge/runner.py`、`local.py` | 执行体抽成 `run_body`，同步 / 后台两条路径共用；调研子 agent 在后台用独立的 `ToolContext` 跑（不再借父侧的）。`bridge.py` / `run_guarded` 只剩同步路径（单测）在用 |
| `src/runtime/agent_loop.py` | `run_turn` 新增 `bg_manager / persist_barrier / trigger / seed_citations / status_note`；后台模式下派发轮不发 `subagent.done`、落库时写当前快照（`running` 或极快任务的终态）；兜底引用只认本批 seed |
| `db/mongodb/repositories/agent_message_repo.py` | `update_subagent_record`（`tool_calls.$.subagent` 位置操作符，并行完成互不覆盖）、`insert_assistant_message`（唤醒轮单行）；`_user_text` 多剥两种注入块 |
| `db/mongodb/models/agent_message.py` | `SubagentRecordEntry.status` 增加 `running` / `cancelled`、新增 `started_at` / `error`；`AgentMessage.trigger` |
| `api/routes/ws/chat.py`、`api/routes/v1/sessions.py`、`main.py` | WS 路由变成薄订阅者（断连只取消订阅）；新增 `session.subscribe` / `subagent.stop` 入站帧；回放接口叠加内存实时状态、把进程重启残留的 `running` 降级为 `cancelled`；删除 / 清空会话会取消该会话的全部任务；应用关闭时统一收尾 |
| `folio-web` | `useAgentChat`：`subagent.*` 改按工具调用 id 跨轮定位、按 `session_id` 过滤帧、处理 `session.state` / `turn.started`、`stop` 与 `stopSubagent` 分开；`AgentChatPanel`：连续的 assistant 各自成块（唤醒回复不覆盖上一轮）、输入框卡片顶部的后台状态条（12-09 已换成 ZCode 式胶囊，见 §9.8）；`SubagentRow`：去掉"整轮结束就按已停止显示"、加独立停止；唤醒回复输出时仍可发言（`preemptable`） |

**验证**：

| 层 | 结果 |
|---|---|
| agent-server 单测 | `test/unit` + `test/workspace`：225 passed / 1 skipped。新增 `test_subagent_background.py` 14 个：非阻塞派发 + 期间自由对话 + 自动唤醒、忙时多任务完成合并成一轮、单独停止与停主回复互不影响、落库屏障顺序、额度拒绝、后台失败带 `error`、调研子 agent 后台运行、断连不杀任务 + `session.state` + 回放叠加 / 重启降级 + 删除会话清理、用户发言抢占唤醒、手动停掉唤醒后结果并入下一次发言、stop 后立刻发言不被拒、回放优先取刚结束的终态 |
| web 类型检查 | `npx tsc --noEmit` 0 错误 |
| 独立无头浏览器（mock WS，桌面 1280 / 手机 390 各一遍） | 5 个场景全过、无页面错误：① 派发后输入框立即解锁、后台跑着时发下一轮照常回答、完成后原行切完成态并新增一条带「后台结果已返回」的汇报（引用 chip 流式期即渲染）；② 状态条 / 行内单独停止，只停那一个；③ 刷新后 `session.subscribe` 恢复进度，离线期间已跑完则静默重拉补齐；④ 唤醒汇报输出时打字 → 停止按钮变发送按钮，发送后半截汇报撤掉、用户问题照常回答、之后重新汇报；⑤ 重连时唤醒回复正在进行 → 按忙碌显示，结束后重拉（前两次拉到未落库的旧数据，第三次补齐）。小球全程 22×22，`glance` 的 `startTime` 不变（601ms）、`currentTime` 单调递增 |
| 本地真实链路（真实 agent-server + MongoDB + 模型网关，调研子 agent） | 2.71 秒派发、`tool_call.completed` 同毫秒返回，**4.47 秒主轮 `turn.done`**；子 agent 在后台跑到 **43.04 秒**（18 次工具、22,554 token、40.3 秒）——主对话比后台任务早解锁约 38.5 秒。期间连发两条消息各约 1 秒答完、没有 `a turn is already running`。43.04 秒 `subagent.done` → 同毫秒 `turn.started{trigger=subagent}` → 48.06 秒汇报结束。回放 7 行 = 3 组 user/assistant + 1 行 `assistant(trigger=subagent)`；子 agent 终态已回写进派发轮那一行。`subagent.stop` 后 1 毫秒回 `cancelled`、没有触发唤醒、落库为 `cancelled`。测试会话已软删；令牌走管道、15 分钟过期、没有落盘 |

无头浏览器抓到并修掉一个真 bug：抢占时"取消唤醒轮"的 `error{preempted}` 帧排在重置"本端已发起"标记之后，导致服务端宣告用户那一轮开始时前端另建了占位——界面上多出一块空的助手头，用户那一轮的回答被错标成「后台结果已返回」。

**与之前不同的地方**：

- 调研子 agent 的 token 不再自动累进父轮 `usage`（后台用独立的 `ToolContext`），改记在 `subagent.stats.tokens`；知识子 agent 本来就只记在 `stats.tokens`。
- 派发轮那一行的 `tool_calls[i].subagent` 先落 `running`，任务结束时再原子回写终态。进程重启后内存里没有对应任务时，回放把它降级成 `cancelled`。
- 自动唤醒会多一轮主模型调用（汇报）。模型被明确告知不要重复派发同一任务，会话额度（默认 10 次）仍是硬上限。

**没有验证 / 上线前要注意**：

- 真实链路只跑了调研子 agent（本机没有 `TAVILY_API_KEY`，它的子循环很快结束，省额度）。**知识子 agent 的后台真实链路没跑**：它的执行体没改、只是搬到后台协程里，引用登记与唤醒轮的 `seed_citations` 只有单测（假 AKS）覆盖。（12-09 已在真实链路跑通，见 §9.8）
- `SessionRuntimeRegistry` 是**进程内**的：WS 重连落到别的 worker 会看不到内存里的运行时（回放把 `running` 降级成 `cancelled`）。现在的部署都是单 worker；将来开多 worker 要先把注册表挪到 Redis。
- prd nginx 下的长连接、`prefers-reduced-motion`、旧会话（改造前落库的同步模式记录）在浏览器里的回放，这次没有看。
- 状态句在"工具运行中"那一阶段会显示原始工具名（`检索「search_knowledge_base」`）：AKS 的 `tool_call.started` 只带 `id` / `name`，参数到完成才到，`extractKnowledgeToolSummary` 取不到参数就回退成工具名。改造前就是这样，这次没动。
- 本地 dev 容器对仓库里任何 `.py` 的保存都会热重载（含 `test/unit/`）。这次改造量大，保存了很多次，重载了很多次。

### 9.8 后台状态换成 ZCode 式胶囊（2026-12-09，D27）

**起因**：用户看过 12-08 晚的版本后说"下方的状态显示应该参考 ZCode，不要用这种框的形式"。原来那条是输入框卡片顶部的灰底通栏（底边线 + 每个任务一整行 + 带字的停止）。

**ZCode 实际是怎么画的**（直接读它安装包里的界面代码，不是凭印象）：

- 底部是一排 **capsule**：胶囊按钮 32px 高、全圆角、0.5px 发丝边、输入框同底色，外面没有通栏容器；整排在输入框上方水平居中。其中"活动"胶囊 = 子智能体头像（多个则向左叠放 6px，最多 3 个）+「活跃中」+ 灰色小数字。
- 点胶囊向上弹出一个 320px 宽、圆角 12px、内边距 8px 的浮层。每个运行中的子智能体是一行**没有边框**的条目（悬停才有一层浅底）：16px 头像 + 标题（最多两行），第二行是已用时（小号、灰色、等宽数字）和右对齐的幽灵「停止」（12px 方块图标 + 文字，24px 高）；整行可点，打开该子智能体的会话。
- 窄屏放不下时胶囊自动隐藏文字只留图标。

**改了什么**（主要是 `folio-web/components/agent/AgentChatPanel.tsx`；`SubagentMascot.tsx` 加了一个可选的 `outline` 属性，不传时画的和原来完全一样）：`BackgroundTasksStrip` 换成 `BackgroundTasksCapsule`，挂在输入框卡片外面、上方居中（`pb-2`）。胶囊 = 吉祥物 22px 叠放（`-space-x-2`，最多 3 个，沿用行上同一个组件；叠放时给吉祥物传 `outline="#fff"`——贴着球轮廓向外约 1px 的一圈，画在它自己的落地投影后面。**别用外层的白色圆底当分隔**：球只占画布的 80%，圆底会比球大一圈，叠放时上面那个的圆底会盖住下面那个球的一条边——用户第一版就看到了"一块白白的"）+「后台处理中」+ 数量；点开向上弹浮层（`w-80`、`max-w-[calc(100vw-1.5rem)]`），条目 = 吉祥物 + 任务（两行截断）+「已用时 N 秒 · 当前动作」+ 右侧「停止」（28px 高，比 ZCode 的 24px 略高，方便手机点）。点条目主体关浮层并滚回对话里对应的那一行；点外面或按 Esc 关闭；没有后台任务时整个不渲染。外部点击 / Esc / 居中浮层的写法沿用本文件里"上下文占用"那个浮层的既有模式（项目没有 Radix，手写）。`questionFallbackOf` 从 `SubagentRow.tsx` 导出，浮层里的任务文本在帧里没有时从工具参数兜底（与行上一致）。没改 `SubagentRow` 的外观，没动后端。

**验证**：

| 层 | 结果 |
|---|---|
| `npx tsc --noEmit` | 0 错误 |
| 无头浏览器·回放路径（预置两条 `running` 记录；桌面 1280 / 手机 390） | 各 28/28：胶囊高 32、与输入框卡片同一中线、在卡片上方不重叠、宽度不到卡片一半（不是通栏）、两个吉祥物均 22×22 且有动画；浮层 320px 宽、在胶囊上方、在视口内；条目有任务 / 已用时 / 停止、纵向不重叠、不露工具名；已用时每秒在走；点条目关浮层且不发停止、点外面关闭；点停止发出 `subagent.stop{session_id,id}`；停掉一个后显示 1、浮层仍开；全部结束后胶囊和浮层一起消失；无页面错误 |
| 无头浏览器·实时路径（模拟真实帧序发一轮；桌面 / 手机） | 各 13/13：开局没有胶囊 → 第 1 轮结束出现「后台处理中 2」→ 浮层里两条任务文本都在（一条来自 `subagent.started.task`，另一条故意把 `task` 置空、从 `tool_call.completed.args` 兜底）→ 进度帧后动作文案更新 → Esc 关闭 → 后台跑着时续聊、胶囊仍是 2 → 一个结束后变 1、悬停提示带任务与动作 → 全部结束消失 |
| 真实链路（一条消息两件事） | 见下 |

**真实链路：一条消息同时派发两个子智能体**（真实 agent-server + MongoDB + 模型网关，用户身份带知识库权限）

输入：「请帮我同时办两件事，都交给后台去查，不要自己凭记忆回答：第一，到我的知识库里查一下 FastSegFormer 的网络结构；第二，调研一下 2026 年 RAG 的主流架构。」

| 时间 | 发生了什么 |
|---|---|
| 0.48s | 发出 |
| 4.27s / 4.28s | 模型在**同一步里发了两个工具调用**（相差 10 毫秒）：`ask_knowledge_agent`、`ask_research_agent`；两个工具各用 3 / 4 毫秒返回句柄 |
| 6.09s | 主轮结束（5.20 秒），两个子 agent 都在后台跑 |
| 6.90 → 8.53s | 第 2 条「先别管后台那两件事，1+1 等于几？」1.63 秒答「2」 |
| 8.54 → 10.00s | 第 3 条「我刚才让你办的那两件事怎么样了？」1.46 秒答"两件都还在后台运行中，尚未返回"，没有重复派发（累计仍是 2 个） |
| 37.84s | 调研子 agent 结束（33.6 秒、4 次工具、7,411 token）→ 同毫秒 `turn.started{trigger=subagent}` → 45.31s 汇报完（7.47 秒）。汇报里主模型自己又调了一次 `web_search` 想佐证，失败后如实说明"没有联网佐证" |
| 148.85s | 知识子 agent 结束（144.6 秒、9 轮、16 次工具、157,065 token、17 条引用）→ 同毫秒唤醒 → 156.90s 汇报完（8.04 秒，正文 3,180 字、42 个 `[cN]` 标记） |
| 回放 | 8 行 = 3 组 user/assistant + 2 行 `assistant(trigger=subagent)`；派发那一行的两个 `tool_calls[].subagent` 都是 `done`（17 条引用 / 0 条） |

两个子 agent 相隔 111 秒结束，所以是**两次独立唤醒**（每次结束时主对话都空闲，立刻汇报）；合并成一次只发生在"前一个还没汇报完、后一个又结束"的时候（单测覆盖）。**知识子 agent 的后台真实链路就此补上**（12-08 晚只跑了调研子 agent）：144.6 秒全程在后台，引用登记、唤醒轮引用标记、终态回写都对。测试会话已软删。

**顺带核实的帧序**（另跑一轮、派发后立刻 `subagent.stop`）：`tool_call.args_delta`×79 → `tool_call.started` → `subagent.started`（键 `id,name,session_id,started_at,task`，`task` 346 字）→ `tool_call.completed`（`args` 是 JSON **字符串**，截 500 字符）→ … → `turn.done`；`subagent.stop` 同毫秒回 `cancelled`、不唤醒。写 mock 时按这个顺序。前端的 `args_delta` 只追加到已存在的工具行上，所以这 79 帧在 `tool_call.started` 之前会被丢掉——不影响，任务文本由 `subagent.started.task` 给、`completed.args` 兜底。

**这次看到、没动的**：

- 主模型的派发回复里会把 `task_id`（`call_…`）和"知识子 agent / 调研子 agent"这些给模型看的称呼原样写进表格给用户看。这是提示词措辞问题（句柄文本和系统提示里没说"别把 task_id 展示给用户"），改它要动 agent-server 的 `.py`，会让用户本地容器热重载、打断正在跑的轮次，所以没有当场改。
- 调研子 agent 在本机没有搜索 key，结果是基于模型内部知识的提纲；主模型在汇报里如实说明了。

## 附录：实现时必须知道的 SDK 行为

以下都是 openai-agents 0.23.1 上实测的结果，写代码时直接按此处理：

- **父 run 的钩子不会传给子 run。** 以后接预算时，记账钩子要在 `as_tool(hooks=...)` 再传一次。
- **失败文案必须自定义。** 不传时 SDK 默认回 "An error occurred while running the tool. Please try again."，会诱导父模型重试；显式传 `None` 则直接抛异常，子 agent 超轮数会把父轮打崩。`run_guarded` 统一在外面兜住，并按错误类型给文案。
- **`timeout_seconds`、`tool_input_guardrails` 是 `FunctionTool` 的字段**，不是 `as_tool()` 的参数；工具的调用入口是 `on_invoke_tool`。本方案不设 `timeout_seconds`。
- **`on_invoke_tool` 要用 runner 传下来的上下文。** 它的实现会读 `ctx.tool_name` 和 `ctx._function_tool_arguments`，手工构造一个 `RunContextWrapper` 去调会失败。调研子 agent 的执行器是在外层工具函数里拿到 runner 的上下文再往里传，没有这个问题（探针 S9 就是这么跑的）。
- **`as_tool()` 不传 `max_turns` 时，SDK 自带默认 10 轮**（`DEFAULT_MAX_TURNS`）。所以"不设上限"要显式传一个很大的数（本方案里是 `NO_LIMIT`）。
- **子 agent 的用量自动累计进父级的 `usage`**（本地执行器）。知识子 agent 的用量在 AKS 的 `result.usage` 里，记到 `stats.tokens`。
- **父会话历史只留"调用 + 结果"**，子 agent 的中间过程不进父上下文。回放依赖落库的 `subagent` 字段。
- **取消会传导到整棵任务树**（实测残留任务 0 个）。停止按钮不需要额外处理。
