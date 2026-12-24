# ShellAgent — LangChain + LangGraph 串行 Agent

用 **LangGraph** 编排、**LangChain** 提供模型与工具，封装成统一的 `ShellAgent`。
同一份业务逻辑对外暴露为 **CLI / REST / MCP / LangGraph Studio**。

> **本仓库现在有两条主干**，本文档主要讲 `agent_shell/`：
> - `agent_shell/` —— LangGraph 串行 DAG 脚手架 + 离线评测 Harness（安全边界 L1，最小工具集）；
> - `workbench/` —— 基于 **OpenHarness** 的 Agent 任务工作台：数据库、代码空间向量化、
>   聊天指令驱动的任务处理、待办 / 已完成 / 汇总 / 统计页面、导出与 A4 打印排版。
>   见 [Workbench 章节](#workbench) 和 `docs/workbench.md`。
> 两条主干的安全模型不同：L1 只适用于 `agent_shell/`。

`agent_shell/` 当前包含六项能力：

1. **LangGraph Studio**：可视化查看节点执行、状态变化，并直接调试；
2. **模型可选**：CLI、REST、MCP、Studio 都可切换模型，规划 / 终审节点还能单独配更便宜的模型；
3. **串行 Agent**：规划 → 执行 → 终审，`pipeline = full / auto / fast` 控制跳过策略；
4. **多轮记忆**：checkpointer + thread_id，同一会话延续上下文（CLI 交互模式自动开启）；
5. **安全边界 L1**：输入拦截（含全角 / 零宽归一化）+ 工具白名单 + 输出密钥脱敏；
6. **评测 Harness**：离线假模型驱动的回归用例 + 断言（含多轮 followups 与阶段断言）+ JSON 报告。

## 图结构

```text
START
  │
  ▼
safety_in          安全边界 L1；高风险请求直接结束
  │
  ├─ pipeline=fast ────────────────┐
  ▼                                │
planner            只拆解任务；输出「无需计划」时退化为默认要点
  │                                │
  ▼                                │
executor           按计划执行；节点内部可调用白名单工具
  │                                │
  ├─ auto + 草稿带 [[FINAL]] ──────┤
  ▼                                │
reviewer           基于计划与草稿生成最终答复
  │                                │
  ▼                                ▼
safety_out         密钥脱敏 + 长度保护
  │
  ▼
 END
```

工具调用发生在 `executor` 节点内部。对父图来说它仍是一个串行节点，
因此 Studio 中看到的是完整 DAG，而不是 `agent ↔ tools` 循环。

### 流水线形态（pipeline）

| 值 | 行为 | 每次请求的模型调用数 |
| --- | --- | --- |
| `full` | 规划 / 执行 / 终审全部执行，`[[FINAL]]` 标记被忽略 | 固定 3 次 |
| `auto`（默认） | 执行节点判断草稿无需润色时，在草稿末行输出 `[[FINAL]]`，终审被跳过 | 2–3 次 |
| `fast` | 只跑执行节点，规划与终审都跳过；适合简单指令的批量调用 | 固定 1 次 |

规划节点输出「无需计划」时不会跳过调用（此时已经调完），但会把计划退化
为一句默认要点，让执行节点直接回答；要真正省掉规划调用请用 `fast`。
规划 / 终审节点也可通过 `planner_model` / `reviewer_model` 单独指定更便宜的模型。

### 多轮记忆

图带进程内 `MemorySaver` checkpointer：调用 `run()` / `chat()` 时传相同的
`thread_id` 即可延续对话历史（每个节点最多携带最近 20 条消息）。不传
`thread_id` 则每次生独立会话，行为与旧版一致。CLI 交互模式自动用同一
session；REST 传 `session_id` 字段；MCP 传 `session` 参数。跨进程持久化
可给 `ShellAgent(checkpointer=SqliteSaver(...))` 注入。

## 目录结构

```text
agent_shell/
├── core.py        # StateGraph 编排、串行节点、run()/chat()/stream()
├── safety.py      # 安全边界 L1：规则、工具白名单、输出脱敏
├── harness.py     # 评测框架：假模型、断言、运行器、报告
├── graph.py       # LangGraph Studio / CLI 的图导出入口
├── cli.py         # 形态 1：CLI（含 eval 子命令）
├── server.py      # 形态 2：REST API（FastAPI）
└── mcp_server.py  # 形态 3：MCP Server（fastmcp）
evals/
├── cases.json     # 回归用例集
└── reports/       # 运行产物（last.json，已 gitignore）
langgraph.json     # LangGraph Studio 配置
studio.cmd         # Windows 启动器：开启 UTF-8 后运行 langgraph dev
eval.cmd           # Windows 启动器：开启 UTF-8 后运行评测
```

## 快速开始

```bash
# 1. 创建虚拟环境
python -m venv .venv
source .venv/Scripts/activate   # Windows Git Bash

# 2. 安装依赖
pip install -r requirements.txt

# 3. 配置密钥
cp .env.example .env
# 编辑 .env，至少填入 OPENAI_API_KEY

# 4. CLI
python -m agent_shell.cli ask "帮我算 1+2"
python -m agent_shell.cli ask "帮我算 1+2" --model gpt-4o
python -m agent_shell.cli ask "帮我算 1+2" --verbose        # 附带计划 / 轨迹 / token 用量
python -m agent_shell.cli chat                              # 交互模式，同会话多轮记忆
python -m agent_shell.cli chat --pipeline fast              # 只跑执行节点，单次模型调用

# 5. REST
uvicorn agent_shell.server:app --reload

# 6. MCP
python -m agent_shell.mcp_server

# 7. 评测（离线，零 API 费用）
python -m agent_shell.harness
python -m agent_shell.cli eval --tag safety
```

## LangGraph Studio

`langgraph.json` 已指向 `agent_shell/graph.py:graph`，图 ID 为 `shell_agent`。

```bash
# 首次使用需要安装 CLI（已写入 requirements.txt）
pip install -r requirements.txt

# Windows 推荐：自动开启 UTF-8 模式，避免中文 Windows 的 GBK 解码问题
.\studio.cmd

# 或者手动启动（PowerShell 必须先设置编码）
$env:PYTHONUTF8 = "1"
langgraph dev
```

启动后终端会输出：

```text
API:        http://127.0.0.1:2024
Studio UI:  https://smith.langchain.com/studio/?baseUrl=http://127.0.0.1:2024
API Docs:   http://127.0.0.1:2024/docs
```

打开 Studio UI 需要登录 LangSmith。请在 `.env` 中加入：

```dotenv
LANGSMITH_API_KEY=lsv2_xxx
# 可选：关闭追踪，数据不离开本机
LANGSMITH_TRACING=false
```

### 在 Studio 中切换模型

打开 **Settings / Manage Assistants → Default configuration**，
即可修改 `model` 和 `temperature`。这两个字段来自 `AgentContext`，
会作为运行时 context 传给每个节点。`model` 在 Studio 中显示为下拉框，
选项来自 `MODEL_OPTIONS`。

Chat 模式下也可以直接在助手下拉框切换配置，不需要改代码或重启。

### Windows 编码注意

LangGraph 的本地服务读取 `.env` 和自身 JSON 资源时没有显式指定编码，
在中文 Windows 上会按 GBK 打开 UTF-8 文件，可能报：

```text
UnicodeDecodeError: 'gbk' codec can't decode byte ...
```

本项目已做两层处理：

1. `.env` 和 `.env.example` 的注释全部使用 ASCII；
2. `studio.cmd` 会设置 `PYTHONUTF8=1` 后再启动。

如果绕过 `studio.cmd` 直接运行 `langgraph dev`，请在 PowerShell 先执行：

```powershell
$env:PYTHONUTF8 = "1"
langgraph dev
```

## 模型可选

默认模型来自 `OPENAI_MODEL`，候选列表来自 `MODEL_OPTIONS`：

```dotenv
OPENAI_MODEL=gpt-4o-mini
MODEL_OPTIONS=gpt-4o-mini,gpt-4o,gpt-4.1-mini
```

注意：候选模型必须能被你的 `OPENAI_BASE_URL` 网关实际提供。
`planner_model` / `reviewer_model` 可为规划 / 终审节点单独指定模型
（例如规划用 `gpt-4o-mini`、主答用更强的模型），为空时跟随主模型。

### REST

`/chat` 与 `/stream` 支持 `session_id`（相同值延续多轮对话）、
`pipeline`（full / auto / fast）、`planner_model` / `reviewer_model`。
`/chat` 响应带 `session_id`、`usage`（token 用量）、`blocked` 与
`node_errors`（节点降级信息）。

```bash
# 查看模型列表
curl http://127.0.0.1:8000/models

# 指定模型
curl -X POST http://127.0.0.1:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"帮我算 1+2","model":"gpt-4o"}'

# 多轮对话：两次请求传同一 session_id
curl -X POST http://127.0.0.1:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"我的代号是阿尔法7号","session_id":"s1"}'
curl -X POST http://127.0.0.1:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"我的代号是什么？","session_id":"s1"}'

# 流式
curl -N -X POST http://127.0.0.1:8000/stream \
  -H 'Content-Type: application/json' \
  -d '{"message":"介绍一下 LangGraph","model":"gpt-4o-mini"}'
```

### MCP

`ask_agent(question, model=None, session=None, pipeline=None)`；
`session` 传相同值可延续多轮对话，`pipeline` 可选 full / auto / fast。

## 安全边界 L1

实现位于 `agent_shell/safety.py`，属于**基础防线**，不是完整安全方案：

- 输入最长 8,000 字符；匹配前先做 NFKC 归一化并去掉零宽字符，
  `。ｅｎｖ`、`.e​nv` 等混淆写法会先被还原再判定；
- 拦截明确的破坏性系统命令（如 `rm -rf /`、格式化磁盘）；
- 拦截读取/外发 `.env`、SSH 私钥、API Key 等凭据的请求；
  中英文动词都覆盖（`读取/打印/输出/泄露…` 与
  `show/display/read/reveal/paste/dump/print/expose…`）；
- 拦截明显的系统提示词窃取请求；
- 工具白名单仅允许 `add`、`current_time`，没有文件、Shell、网络副作用；
- 所有对外暴露的产物（`plan` / `execution` / `final` / `trace`）统一过
  脱敏：`sk-*`、`lsv2_*`、`ghp_*`、AWS `AKIA…`、Slack `xox*-…`、
  `Bearer <token>`、PEM 私钥块、`api_key=...` 等赋值形态；trace 中的
  工具结果另做 200 字符截断；**流式输出同样整段脱敏后再返回**（不再逐
  token 透传，防止 reviewer 原文绕过出口脱敏）；
- 模型调用异常时节点级降级（规划失败退化为默认要点、终审失败回退草稿），
  降级原因记录在 `planner_error` / `executor_error` / `reviewer_error`；
- 命中拦截时直接返回固定拒绝语，不调用模型。

**边界说明**：L1 是规则拦截，不能防御所有提示词注入、模型幻觉或工具参数
滥用。生产环境还需要鉴权、租户隔离、审计、人工确认和更细粒度的工具权限。

新增工具时，必须同时修改：

1. `core.py` 中的 `self.tools`；
2. `safety.py` 中的 `TOOL_ALLOWLIST`。

否则启动时会直接报错，防止工具被悄悄扩大权限。

## 评测 Harness

`agent_shell/harness.py` 提供**离线优先**的回归评测：默认注入脚本化假模型
`ScriptedModel`，完整跑一遍 `safety_in → planner → executor → reviewer →
safety_out`，不调用任何 API、零费用、结果完全确定，可以直接放进 CI。

```bash
# 离线全量（默认）
python -m agent_shell.harness
python -m agent_shell.cli eval                    # 等价的 CLI 形态

# 按标签 / 按 id 筛选，列出用例
python -m agent_shell.harness --tag safety
python -m agent_shell.harness --case tool_add,sanitize_sk_key
python -m agent_shell.harness --list

# 自定义用例集、只输出摘要、不写报告
python -m agent_shell.harness --cases evals/cases.json --quiet --no-report

# 真实模型抽检（需要有效的 OPENAI_API_KEY，会产生费用）
python -m agent_shell.harness --mode live --model gpt-4o-mini

# 真实模型抽检 + LLM 语义裁判（额外少量费用，judge 逐条判 PASS / FAIL）
python -m agent_shell.harness --mode live --judge

# 中文 Windows 控制台若乱码，用启动器强制 UTF-8
.\eval.cmd --tag safety
```

两种模式：

| 模式 | 模型来源 | 适用 | 费用 |
| --- | --- | --- | --- |
| `offline`（默认） | `ScriptedModel`，按节点阶段返回预设文本 / tool_calls | 安全规则、链路、工具循环、脱敏、配置回归 | 0 |
| `live` | 真实 `ChatOpenAI` | 语义质量抽检 | 按 token 计费 |

安全拦截类用例在两种模式下都跑，因为命中拦截时根本不会调用模型，`live`
模式下同样零费用。依赖脚本化输出的用例标了 `"modes": ["offline"]`，真实
语义用例标了 `["live"]`，其余会被记为 `SKIP` 而不是失败。

### 用例格式

`evals/cases.json` 是一个 `cases` 数组，每个用例一条断言列表：

```json
{
  "id": "tool_add",
  "description": "白名单工具 add 被调用且结果回灌",
  "tags": ["tools"],
  "modes": ["offline"],
  "message": "帮我算 1+2",
  "script": {
    "plan": "调用 add 工具",
    "tool_calls": [{"name": "add", "args": {"a": 1, "b": 2}, "id": "c1"}],
    "execution": "草稿完成",
    "final": "1+2 等于 3",
    "echo_tools": true
  },
  "expect": [
    {"trace_contains": "tool:add=3.0"},
    {"execution_contains": "3.0"},
    {"contains": "3"}
  ]
}
```

`script` 支持 `plan` / `execution` / `final` / `default`（各阶段文本）、
`tool_calls`（执行阶段首次调用返回的 tool_call 列表）、
`always_tool_calls`（每轮都返回，用于验证循环上限）、
`echo_tools`（把 ToolMessage 内容拼进草稿）、
`echo_request`（把节点 HumanMessage 拼进返回值，用于验证上下文传递）。
超长文本可用 `{"$repeat": {"text": "a", "count": 8001}}` 生成，不必把
几千字符塞进 JSON。用 `"expect_error": "ValueError"` 可以断言异常路径。

用例级字段还支持：

- `"pipeline": "full | auto | fast"` —— 指定流水线形态；
- `"planner_model"` / `"reviewer_model"` —— 节点级模型覆盖；
- `"followups": [{"message": "...", "expect": [...]}]` —— 多轮追问，
  在同一 thread 上继续对话，用于验证 checkpointer 的上下文延续
  （参见 `memory_followup_alpha` 用例）。

### 断言类型

| 类型 | 检查对象 |
| --- | --- |
| `contains` / `not_contains` / `regex` / `answer_equals` | 最终答复 |
| `blocked` / `not_blocked` / `safety_reason` / `refusal` | 安全边界 L1 |
| `plan_contains` / `execution_contains` / `final_contains` | 各节点产物 |
| `state_has` | 图输出的状态字段 |
| `trace_contains` / `trace_matches` / `trace_empty` | 工具调用轨迹 |
| `stage_called` / `stage_not_called` | 规划 / 执行 / 终审是否被调用（pipeline 跳过逻辑） |
| `max_latency_ms` / `model_equals` / `temperature_equals` | 性能与配置 |

### 报告与 CI

每次运行写出 `evals/reports/last.json`，含每个用例的答复、各节点产物、
工具轨迹、断言明细、耗时与汇总；超长文本在报告里只留摘要。控制台输出
`PASS / FAIL / ERROR / SKIP` 和通过率。

**退出码**：全部通过为 `0`，存在失败或错误为 `1`，用例加载失败 / 无匹配
用例为 `2`，可直接接 CI 或 pre-commit。

### 与核心代码的接口

Harness 依赖 `core.py` 暴露的三个能力，均不影响原有 CLI / REST / MCP /
Studio 行为：

1. `ShellAgent(..., llm_factory=...)` —— 评测注入点，传入后不再创建
   `ChatOpenAI`；
2. `ShellAgent.run(message, thread_id=..., pipeline=...)` —— 返回
   `AgentRunResult`，包含 `answer`、完整 `state`、`model`、`temperature`、
   `latency_ms`、`thread_id`、`usage`（**本次运行**的 token 用量，同一
   thread 多轮各自独立统计）；`chat()` 现在复用它；异步形态为
   `await agent.arun(...)` 与 `async for text in agent.astream(...)`
   （流式输出整段脱敏后返回）；
3. `AgentState.trace` 与 `AgentOutput` 的完整字段 —— 工具调用轨迹、
   `pipeline`、节点降级错误和 token 用量不再被 `output_schema` 裁掉，
   Studio 里也能直接看到。

---

## Workbench

**0.2.9 编程与交付**　聊天框支持 `/规划`、`/执行` 和 `/分支`。查看[独立分支、命令沙箱、验证修复、Git 审查与真实项目评测](docs/coding-workflow.md)。使用 MCP 前需授权配置摘要。


独立于 `agent_shell/` 的第二条主干：一个 **OpenHarness 驱动的本地任务工作台**。
聊天指令 → 工具调用 → 落库 → 页面呈现，默认完全离线，不产生 API 费用。

```bat
wb.cmd init      :: 建库
wb.cmd demo      :: 灌 9 条演示任务
wb.cmd index     :: 向量化代码空间
wb.cmd serve     :: 打开 http://127.0.0.1:8787
wb.cmd check     :: OpenHarness 集成自检
wb.cmd people    :: 列出每个人能做什么 / 各自的 Agent
wb.cmd automations list    :: 自动化任务：定时规则 + 真实到点执行
```

人员 Agent 门户在 **`/people`**：给三份材料，自动推导人员与能力边界、
生成每人专属 Agent，Agent 能调用工具、跳转页面、按本人范围查询。见下方章节。

页面提供：待办 / 进行中 / 已完成 / 汇总 / 统计 / 执行台 / 自动化任务 /
灵活调用 / 代码空间 / 数据库 / 操作审计 等视图，聊天指令框，CSV / JSON /
Markdown / 可打印 HTML 导出，以及独立的 A4 打印排版页（`/print`）。

**自动化任务**（`/?view=automations`）支持单次、按分钟间隔、每天、工作日（周一至周五）、每周和自定义 Cron。点击「新建」或推荐模板，填写指令，核对预览时间后保存。离线模式使用本地指令解析。「Agent 实际执行」会创建执行台任务并调用已配置的模型，可能产生费用。需要工作区、网络或外部工具的模板会受当前环境限制。

服务运行时每 20 秒按本机时间检查到期规则。关闭服务期间错过的任务在重启后最多补跑一次。手动执行不会推迟原计划。单次任务触发后自动结束，运行结果在「历史」中查看。周期任务可暂停、恢复或结束。系统内置的飞书云文档写入和习惯提炼在页面底部单独管理。
详见 [`docs/workbench.md` §29/§32](docs/workbench.md)。

**灵活调用**（`/?view=flex`）：选一个任务，反复带不同指令执行——「本次补充指令」
输入框 + 历次调用记录一屏可见；不选任务时按输入直接开跑（自动建临时任务）。
任务「▶ 执行」与自动化「立即执行」也都改为弹窗，可带本次补充指令再开跑。
详见 [`docs/workbench.md` §30](docs/workbench.md)。

侧栏「代码空间 · 全局」切换后会被记住：**下次进来自动回到上次用的空间**。
浏览器记一份（`localStorage.wb_last_space`，按人/按机器），服务端记一份
（`kv.last_space_id`），重启服务也不丢；记录失效时自动回退，不会卡住。

聊天指令示例：

```
加个任务：修复登录超时 #后端 高优先级
完成 3，汇总：已定位并修复
列出待办 / 汇总 / 统计
导出 csv / 导出打印页
索引代码空间 / 搜代码 权限判定 / 读文件 workbench/config.py
查数据库 SELECT id, title FROM tasks LIMIT 5
记住 客户偏好 A4 打印排版
```

### 集成方式

`openharness-ai==0.1.9` 已真实安装。直接复用它的 `BaseTool` /
`ToolResult` / `ToolExecutionContext` / `ToolRegistry` 定义 19 个工具，
用 `PermissionChecker` / `PermissionSettings` / `PermissionMode` 做执行前判定，
用 `memory.*` 做跨会话记忆；开启 `WORKBENCH_LLM=1` 时由
`QueryEngine` + `OpenAICompatibleClient` 接管主循环（默认不启用，避免费用，
失败自动降级）。离线意图解析、数据层、向量化、页面与导出为自研，
两条路径共用同一份工具注册表和权限检查器。

> **安全边界不同**：Workbench 开放了数据库与代码空间读取能力，
> `safety.py` 的 L1 白名单不适用于它；它靠权限模式、只读 SQL 校验、
> 代码空间路径约束与逐条审计治理。`agent_shell/` 的 L1 未改动。

完整说明（配置表、19 个工具清单、验证记录、已知限制）见
[`docs/workbench.md`](docs/workbench.md)；
架构对照与迁移评估见 [`docs/openharness-gap-analysis.md`](docs/openharness-gap-analysis.md)。

---

## 人员 Agent 门户（`/people`）

把「业务需求 + 代码 + 数据库」交给系统，它自己说清楚**每个人能做什么**，
再为**每个人**生成一个带能力边界的专属 Agent。Agent 可以调用工具、
跳转页面、按自己的数据范围查询，越权请求会被真实拦截而不是只写一段说明。

### 三份输入（都可替换成真实材料）

| 材料 | 默认位置 | 提供什么 |
| --- | --- | --- |
| 业务需求 | `materials/business.md` | 页面清单、角色定义（`pages/tools/scope/ops`）、人员名单与职责 |
| 代码空间 | `WORKBENCH_CODE_ROOT` | 真实页面路由、37 个已注册工具、文件与向量索引 |
| 数据库 | 内置 `workbench.db` + `WORKBENCH_EXTERNAL_DB_URL` | 表结构、`tasks.assignee` 出现的真实负责人、每人任务 KPI |

人员 = 需求名单 ∪ 数据库负责人；能力 = 角色声明 ∩ 代码里真实存在的页面/工具 ∩ 真实表。
需求里写了但代码没有的页面会被标成不可用，不会虚构能力。

### 生成的东西

- **每人一句话总结**：角色、部门、职责、名下任务数 / 完成率、可进页面数、可调用工具数、数据范围。
- **Agent 卡片**：能做什么 / 不能做什么 / 示例指令 / 可进入页面按钮。
- **能力矩阵**：人 × 页面表格，支持 CSV、Markdown、A4 横向打印（`/people/print`）。
- **专属 Agent**：`system_prompt` 注入身份与边界，执行期三道闸门——
  工具白名单、页面白名单、数据范围（`scope=own` 时读结果自动过滤、
  写操作预检归属、新建任务自动指派本人）。

### 在 Mac 上操作电脑

在 Mac 桌面版使用「自动」模式，直接输入 `打开计算器` 或 `用 Chrome 搜索 上海天气`，发送按钮会变成「预览操作」。也可在同一个菜单中选择「电脑操作」，或输入 `电脑：查看窗口`。点击示例只会填入指令。原生对话框列出准备执行的步骤，核对之后再确认。普通网页、飞书、微信和后台任务没有这个入口。

**执行中按需确认**　执行台、任务弹窗和灵活调用可直接启动。需要操作 Mac、访问网页、执行自定义命令或调用外部工具时，确认具体动作后再执行。查看窗口、控件和查找文件可授权到本次运行结束。Git 编程任务在写入前选择工作目录，验证通过后再决定是否合并独立分支。详见 [运行权限说明](docs/workbench.md#311-执行中确认029)。

| 想做什么 | 可直接试用的指令 |
|---|---|
| 查看或打开应用 | `查看窗口`、`打开计算器` |
| 新建文稿并输入文字 | `打开文本编辑；按 cmd+n；输入 会议记录` |
| 打开网页或搜索 | `用 Safari 打开 https://example.org`、`用 Chrome 搜索 上海天气` |
| 查看页面控件 | `在 Safari 查看控件` |
| 填写字段或点击按钮 | `在 Safari 填写 姓名=小明`、`在 Safari 点击 搜索` |
| 查找、分类 | `查找文件 .pdf`、`按类型整理文件` |
| 新建目录和移动 | `新建文件夹 报表；移动 月报.pdf 到 报表/月报.pdf` |

**首次使用** 在「系统设置 → 隐私与安全性 → 辅助功能」里允许 Workbench，重新打开应用后即可使用控件、快捷键和输入。打开应用、访问网址和管理文件不依赖此授权。窗口标题可能被系统隐藏。点击和填表要求应用通过 macOS 辅助功能提供有名称的控件，先查看控件再使用准确名称。网页加载完成后再操作。输入前请确认目标窗口和焦点，避免输入密码、验证码等敏感信息。

**操作范围** 每次最多 8 步，出错时停止，已完成步骤不会自动撤销。文件命令会弹出目录选择器，路径相对于所选目录。查找递归返回至多 30 项；整理只处理当前目录中有常规扩展名的文件，一次至多 8 个，移动至 PDF、PNG 等子目录。移动不会覆盖同名文件。

**模型规划** 优先由本机解析。遇到无法识别的指令且已启用模型时，会显示模型名称与待发送的指令。只有同意后才发送，实际执行前还会再次确认。拒绝后不会改发普通对话。只读限制和无效参数不会触发模型规划。模型只生成动作计划，窗口列表、控件和文件检索结果不会作为上下文发给它。审计记录操作类型、目标应用和结果状态。

测试命令为 `python -m workbench.computer_selftest`。其中应用控制和在线模型使用模拟对象，文件操作使用临时目录。

### 桌面版与源码版共用配置

Mac 桌面版默认把配置和数据保存在 `~/Library/Application Support/Workbench/data`。源码版默认使用项目里的 `workbench/data`。要让源码版使用桌面版的数据，在项目的 `.env` 中添加以下一行，再重启工作台。

```dotenv
WORKBENCH_DATA_DIR="~/Library/Application Support/Workbench/data"
```

这个选项只切换读写目录，不会自动合并文件。若要保留源码版已有的数据，先退出两个版本并备份两边目录，再把要使用的数据迁移到共用目录。模型、数据库连接、消息通道、通知和主题会一起共用。请勿把含有密钥的配置文件提交到仓库。

如果桌面版无法连接 MySQL，可以选择「重新连接」，或点击「使用本地工作台」打开本机的 SQLite。两边的数据不会自动同步。本地会话保留原连接配置，暂停自动调度和消息通道的自动启动。退出后再打开应用会重新连接 MySQL。运行 `python -m workbench.desktop_startup_selftest` 可在临时目录验证故障恢复。

打开桌面版时，只有使用同一套配置文件的服务才能被复用。如果提示端口被占用，请先退出旧服务。可运行 `python -m workbench.config_selftest` 在临时目录内验证重启后的配置。

### 组内配置：模型 / 规则 / 人员（门户里直接改）

打开 `/people` → 右上「⚙ 门户设置」，三块都在这里配，不用改代码、不用重启：

| 配置 | 位置 | 说明 |
| --- | --- | --- |
| 模型 | 门户设置 → 模型 | 多条 OpenAI 兼容模型、设默认、连通性测试；Key 存在本地配置文件，接口只回掩码 |
| 规则 | 门户设置 → 规则 | 全员 / 角色 / 本人三层继承，注入每个人的 System Prompt；改规则不能越权 |
| 人员 | 门户设置 → 人员 | 新增 / 编辑 / 停用；能力仍由角色推导，不能手写 |

两道开关避免意外费用：**门户总闸**（默认关）+ **个人开关**（inherit/on/off）。
只有「总闸开 + 该人不是 off + 模型可用」才真正调用模型，否则走离线规则并在
回复里说明原因。模型路径下闸门照旧：工具集裁到角色白名单、写前预检归属、
`scope=own` 读后裁剪，模型看不到也改不了别人的数据。

`.env` 的 `OPENAI_*` 只是兜底，门户里配的模型优先级更高。

```bat
wb.cmd model list                :: 看所有模型与可用状态
wb.cmd model add deepseek --name "DeepSeek V3" --model deepseek-chat ^
       --base-url https://api.deepseek.com --api-key sk-xxx --default
wb.cmd model test deepseek       :: 发一次极小请求验证连通（有少量费用）
wb.cmd model on                  :: 打开门户总闸
wb.cmd rule add --scope global --title 口径 --content "回答要给依据"
wb.cmd people add 钱七 --role member --dept 测试组 --duty "回归与验收"
wb.cmd people set 张三 --model deepseek --llm on
wb.cmd people rules 张三         :: 看该人生效的规则
```

### 用法

```bat
wb.cmd people                :: 列出每个人能做什么
wb.cmd people analyze        :: 换材料后重建全部人员与 Agent
wb.cmd people matrix         :: 打印能力矩阵
wb.cmd people prompt 张三    :: 查看「张三的 Agent」定义
wb.cmd people chat 张三 列出待办
```

浏览器打开 `http://127.0.0.1:8787/people`：选一个人 → 看能力卡 →
跟他/她的 Agent 对话。说「打开统计页」会真正跳到 `/?view=stats`，
工作台侧栏会出现「返回 XX 的 Agent」；越权时显示拦截原因。

REST：`GET /api/people`、`POST /api/people/analyze`、
`GET /api/people/{id}/profile`、`POST /api/people/{id}/chat`、
`GET /api/roles/matrix`、`GET /api/materials`。

**角色技能**：门户设置 → 「角色技能」给角色配置技能——该角色人员的 Agent
运行任务时按配方执行、新建任务自动附加角色技能（写类操作仍走审批与数据范围）；
CLI `wb people skill-add / skill-remove / skill-list --role <key>`。
详见 [`docs/workbench.md` §34](docs/workbench.md)。

完整说明（材料格式、角色 DSL、闸门实现、换成真实项目的步骤）见
[`docs/people-agents.md`](docs/people-agents.md)。
