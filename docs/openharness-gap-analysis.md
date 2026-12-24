# py-agent-shell ↔ OpenHarness 架构对照与迁移评估

> 评估日期：2026-11-11
> 评估对象：`D:/agent/py-agent-shell` 与 `HKUDS/OpenHarness`（`openharness-ai` 0.1.9）
> 范围：只做架构对照、差距清单与迁移路径分析，**本次不改动任何代码**
> 结论性质：以下事实均来自本地实测与官方仓库 / PyPI 原文，推测与文档缺口已单独标注

---

## 1. 一句话结论

**两者不是同类东西，不建议直接替换；推荐「分阶段借鉴 + 保留现有 LangGraph 编排」。**

- `py-agent-shell` 是把**一张严格串行的 LangGraph DAG** 包装成 CLI / REST / MCP / Studio 四种形态的**应用脚手架**，安全模型建立在"最小工具白名单"上（只有两个无副作用纯函数）。
- `OpenHarness` 是 Python 版 Claude Code，属于**通用 Agent 运行时**：43 个工具、真实文件 / Shell / 网络能力、权限治理、跨会话记忆、多智能体协调。

真正的关键不在"缺几个模块"，而在**两个前提性差异**：

1. **执行范式**：无环串行 DAG ↔ 可持续循环的 agent loop；
2. **安全模型**：白名单只允许 2 个纯函数 ↔ 43 个带副作用工具 + 权限规则 + 审批。

在明确"到底开放哪些能力"之前动工具层，会把现有安全边界整个推翻。

---

## 2. 事实基线

### 2.1 py-agent-shell（本地实测）

| 项 | 值 |
| --- | --- |
| Python | 3.13.14（`.venv`） |
| 核心依赖 | langchain 1.4.9 / langchain-core 1.7.6 / langchain-openai 1.7.4 / langgraph 1.2.20 / langgraph-cli 0.4.42 |
| 服务依赖 | fastapi 0.162.2 / fastmcp 4.1.6 / typer 0.28.0 / pydantic 2.14.3 / openai 3.46.0 / uvicorn 0.54.0 |
| 代码规模 | `agent_shell/` 8 个 py 文件；核心（不含 `harness.py`）约 902 行 |
| 主要文件 | `core.py` 555 行、`safety.py` 120 行、`cli.py` 99 行、`server.py` 88 行、`mcp_server.py` 27 行、`graph.py` 13 行 |
| 附加产物 | `harness.py` 697 行、`evals/cases.json` 353 行、`README.md` 307 行 |
| 图拓扑 | `START → safety_in → planner → executor → reviewer → safety_out → END`，安全命中时条件边直达 END |
| 工具 | `add`、`current_time`；白名单 `frozenset({"add", "current_time"})`；executor 内部最多 4 轮工具循环 |
| 记忆 | 无 checkpointer、无 `thread_id` / `configurable`、无 store |
| 对外形态 | CLI（`ask`/`chat`/`eval`）、REST（`/chat` `/stream` `/models` `/health`）、MCP server、LangGraph Studio |

### 2.2 OpenHarness（官方仓库 / PyPI 原文核实）

| 项 | 值 |
| --- | --- |
| 版本 / 许可证 | `openharness-ai` **0.1.9**，**MIT** |
| 运行时要求 | `requires-python >= 3.10`；构建后端 hatchling；包位于 `src/openharness` |
| 入口 | `oh` / `openh`（Windows）/ `openharness` / `ohmo` |
| 运行依赖（19 个） | anthropic、openai、rich、prompt-toolkit、textual、typer、pydantic、httpx、websockets、mcp、pyperclip、pyyaml、questionary、watchfiles、croniter、slack-sdk、python-telegram-bot、discord.py、lark-oapi |
| 不含 | **langchain / langgraph**（两套栈互不依赖） |
| 子系统 | `engine/`、`tools/`、`skills/`、`plugins/`、`permissions/`、`hooks/`、`commands/`、`mcp/`、`memory/`、`tasks/`、`coordinator/`、`prompts/`、`config/`、`ui/` |
| 工具 | 43 个，分 File I/O / Search / Notebook / Agent / Task / MCP / Mode / Schedule / Meta 九类 |
| 工具约定 | Pydantic `input_model` 校验、自描述 JSON Schema、执行前权限检查、`PreToolUse` / `PostToolUse` 钩子 |
| 权限 | `Default`（写/执行前询问）、`Auto`（全放行）、`Plan`（禁写）；`settings.json` 支持 `path_rules` 与 `denied_commands`；CLI 有 `--dangerously-skip-permissions` |
| 记忆 | `CLAUDE.md` 发现与注入、`MEMORY.md` 跨会话持久化、上下文自动压缩（保留 task state / channel logs）、会话恢复 |
| 配置 | `.openharness/`（项目级）、`~/.openharness/`（用户级）；skills 兼容 `anthropics/skills` 与 `claude-code/plugins` |
| 预演 | `oh --dry-run` 只解析配置 / 鉴权 / skills / 工具 / MCP，不调用模型也不执行工具 |
| 评测 | **没有 `evals` / `benchmark` 子系统**；只有 114 个单元/集成测试与若干 E2E 脚本 |
| 测试 | `uv run pytest -q`、`scripts/test_harness_features.py`、`scripts/test_real_skills_plugins.py` |

自定义工具的官方扩展示例（可作为借鉴模板）：

```python
from pydantic import BaseModel, Field
from openharness.tools.base import BaseTool, ToolExecutionContext, ToolResult

class MyToolInput(BaseModel):
    query: str = Field(description="Search query")

class MyTool(BaseTool):
    name = "my_tool"
    description = "Does something useful"
    input_model = MyToolInput

    async def execute(self, arguments: MyToolInput, context: ToolExecutionContext) -> ToolResult:
        return ToolResult(output=f"Result for: {arguments.query}")
```

`settings.json` 权限示例：

```json
{
  "permission": {
    "mode": "default",
    "path_rules": [{"pattern": "/etc/*", "allow": false}],
    "denied_commands": ["rm -rf /", "DROP TABLE *"]
  }
}
```

> **文档缺口（落地前须读源码确认）**：官方 README 未给出 `MEMORY.md` 的默认持久化目录、自动压缩触发阈值、`settings.json` 的完整默认路径、hooks 配置 schema。第三方资料提到"上下文 85% 阈值、压缩到窗口 50%"，但官方 README 中没有该表述，不能直接当作事实。

---

## 3. 逐层对照

| 层 | py-agent-shell 现状 | OpenHarness | 差距性质 |
| --- | --- | --- | --- |
| 核心层 | `ShellAgent` 包一张图，提供 `run/chat/stream`、`AgentContext/State/Output/RunResult`、`llm_factory` 注入点 | `engine/` 的 `QueryEngine` + `RuntimeBundle`，流式 tool-use 主循环，多 provider adapter | 我们是一次性前向流水线；它是可恢复、可多轮的运行时 |
| 编排层 | 五节点串行无环 DAG + 条件边；Studio 可视化 | `coordinator/` 子智能体孵化、团队注册、并行 spawn；`tasks/` 后台任务；agent loop 本身即编排 | 我们无子智能体、无并行、无后台任务；但无环 DAG 是刻意设计，属优势 |
| 工具层 | 2 个纯函数，两处硬编码，无 schema 层 / 权限层 / 钩子 | 43 工具 + `BaseTool` 注册表 + 权限 + hooks + 按需 skills + MCP client | **机制差距远大于数量差距** |
| 记忆层 | 基本为零（见下） | `memory/` + `prompts/` + 自动压缩 + 会话恢复 | 短期与长期记忆双缺 |
| 安全 | `safety.py` L1：输入长度、4 类正则、工具白名单、输出脱敏、固定拒绝语 | `permissions/` + `hooks/` + 路径/命令规则 + 交互审批 + `--dry-run` | **根本冲突**，见 3.5 |
| MCP | `mcp_server.py` 把 agent 暴露成 MCP **server** | `mcp/` 是 MCP **client**（调外部工具） | 方向相反，可共存 |
| 配置 / 可观测 | `AgentContext`（model/temperature）进 Studio 面板；`.env` | `config/` 多层配置 + migrations、`settings.json`、插件目录、dry-run 预演 | 我们缺持久化配置与审计 |
| 评测 | 自研离线 harness，23 用例 + JSON 报告 + CI 退出码 | 无 evals 子系统 | **我们反而领先** |

### 3.1 核心层

`ShellAgent` 已经把模型选择、状态定义、流式输出、结果观测收敛到一个入口，`llm_factory` 也留了注入点，这个抽象本身是健康的。差距有两点：模型写死为 `ChatOpenAI`（虽然支持 `OPENAI_BASE_URL` 网关），没有 provider 抽象；以及每次 `run()` 都是全新输入，没有"会话 / Run"这一层概念，因此谈不上恢复与续跑。

OpenHarness 的 provider adapter 甚至能复用 Claude Code / Codex 的订阅登录而不额外要 API Key，这对我们这种"避免产生 API 费用"的开发约束很有吸引力，值得单独评估。

**借鉴方向**：把 `llm_factory` 从"评测注入点"升格为正式的 provider 接口；引入 `session_id` / `thread_id` 概念，但不必换掉 `ShellAgent`。

### 3.2 编排层

README 里明确写着："工具调用发生在 executor 节点内部，对父图来说仍是串行节点，因此 Studio 中看到的是完整 DAG，而不是 `agent ↔ tools` 循环。"这是**有意为之的可观测性设计**，接 OpenHarness 的 loop 会直接丢掉它。

缺的是任务级能力：并行、子任务、后台执行、中断恢复。这些在 LangGraph 生态内可以用 subgraph / `Send` / checkpointer 补齐，不一定要引入第二套编排引擎。

**借鉴方向**：先补"任务"抽象和会话恢复；多智能体协调放到最后，且优先用 LangGraph 原生能力实现。

### 3.3 工具层（优先级最高）

当前新增一个工具要改 `core.py` 的 `self.tools` 和 `safety.py` 的 `TOOL_ALLOWLIST` 两处（README 已明确写了这条约束）。工具靠 `@tool` 类型注解隐式生成 schema，没有显式的 `input_model`，没有执行前权限判定，也没有生命周期钩子；白名单只在 executor 内部按名字比对。

OpenHarness 的价值不在于 43 这个数字，而在于**一条完整的工具管线**：注册表 → Pydantic 校验 → JSON Schema 自描述 → 权限检查 → PreHook → 执行 → PostHook → `ToolResult`。此外还有 `ToolSearch` 这类按需发现机制，避免把 43 个 schema 一次塞进上下文。

**借鉴方向**：先做注册表与单点白名单派生（零安全增量、纯重构），再逐步加 schema / hooks / 发现机制。

### 3.4 记忆层

代码层面已核实：`builder.compile()` 未传 checkpointer，全项目没有 `thread_id` / `configurable` / `store`。`add_messages` reducer 只在单次 `graph.invoke` 内累加；CLI `chat` 循环、REST `/chat`、MCP `ask_agent` 每次都只传一条新 `HumanMessage`，跨轮拿不到历史。`.langgraph_api/*.pckl` 是 `langgraph dev` 服务端托管的 checkpoint，不是项目代码，脱离 Studio 即失效。

好消息是地基在：`messages` 已是 reducer 字段，`_safety_in` 也已经写了"同一 thread 再次运行时清掉上一轮内部状态"的清理逻辑，补记忆不需要改图结构。

**借鉴方向**：短期记忆用 LangGraph 原生 checkpointer（`InMemorySaver` / `SqliteSaver`）+ `thread_id`，比照搬 `MEMORY.md` 更贴合现有栈；长期记忆再做 store + 摘要压缩。同时必须配消息窗口策略——`safety_out` 每轮追加一条 AIMessage，接上 checkpointer 后 `messages` 会无限累积。

### 3.5 安全与权限（前提性决策）

这是整个评估里最需要产品决策的一点。

`safety.py` L1 是**规则前置拦截 + 能力最小化**：输入最长 8000 字符、4 类正则拦截、`TOOL_ALLOWLIST` 只允许两个纯函数、输出密钥脱敏、命中即返回固定拒绝语。README 自己标注"属于基础防线，不是完整安全方案，不能防御参数级滥用"。

OpenHarness 是**能力开放 + 治理**：默认允许文件读写与 Shell，靠三级权限模式、`path_rules`、`denied_commands`、交互审批和 hooks 约束。

一旦引入 `Write` / `Bash` / `WebFetch`，白名单模型立即失效，L1 的正则也拦不住"参数级"滥用（例如写敏感路径、外发数据）。反过来，如果一直只保留两个纯函数，那 43 个工具、permissions、hooks 全都没有落点。

**结论**：必须先回答"这个架子要不要开放有副作用的工具能力"。要开放，就把白名单升级为**能力分级 + 路径/参数规则 + 审批钩子**，并把 L1 保留为快速前置拦截；不开放，就只借鉴 OpenHarness 的注册表、记忆和配置机制，不碰它的工具箱。

### 3.6 MCP 方向相反，可共存

我们是 MCP **server**（`ask_agent` 供外部调用），OpenHarness 是 MCP **client**（`MCPTool`、`ListMcpResources`、`ReadMcpResource`，含 HTTP transport 与自动重连）。补 client 侧会显著扩大能力面，必须与 3.5 的权限模型同步设计，不能单独上。

### 3.7 评测层：不要替换

OpenHarness 官方 README 与架构清单里**没有 `evals/` 或 `benchmark/` 子系统**，只有 pytest 与 E2E 脚本。我们自研的 `harness.py` 提供离线假模型、23 条回归用例、逐字段断言、JSON 报告与 CI 退出码，在这一维度上反而更完整。

因此「旧产物先不动」是合理决定。唯一建议是后续把 `harness.py` 改名为 `eval_harness.py` 或移入 `evals/`，避免与 OpenHarness 的 "Harness" 概念混淆。

---

## 4. 差距清单（按优先级）

| 优先级 | 差距 | 影响 | 借鉴来源 | 风险 |
| --- | --- | --- | --- | --- |
| **P0-1** | 安全模型与工具能力未定 | 决定后续所有改动方向 | `permissions/` `hooks/` | 前提性，须先做产品决策 |
| **P0-2** | 工具注册表缺失、白名单两处硬编码 | 新增工具易漏配、无法做参数级校验 | `tools/base.py` | 低（纯重构） |
| P1-1 | 无短期记忆（checkpointer + thread_id） | 多轮对话无状态，REST/MCP 体验断裂 | `memory/`（概念） | 中，需配消息窗口 |
| P1-2 | 无 provider 抽象 | 只能走 OpenAI 兼容协议 | `engine/` adapters | 低 |
| P1-3 | 无参数级权限与 hooks | 开放写工具后无法治理 | `permissions/` `hooks/` | 中 |
| P2-1 | 无长期记忆 / 上下文压缩 | 长会话撑爆上下文 | `memory/` `prompts/` | 中 |
| P2-2 | 无任务 / 子智能体协调 | 无法并行与委派 | `coordinator/` `tasks/` | 高（架构级） |
| P2-3 | 无 MCP client | 无法接外部工具生态 | `mcp/` | 中，与权限耦合 |
| P2-4 | 无多层配置 / 预演 | 配置散在 `.env`，无审计与静态检查 | `config/` `--dry-run` | 低 |
| P2-5 | 无 skills 按需加载 | 能力扩展只能改代码 | `skills/` `plugins/` | 中 |

---

## 5. 三种落地方案对比

| | A. 参照架构补齐（推荐） | B. 直接集成 OpenHarness | C. 混合：引入包但保留 LangGraph |
| --- | --- | --- | --- |
| 做法 | 保留现有 DAG 与安全边界，按分层逐项自研补齐 | `pip install openharness-ai` + adapter，用它的 engine/tools/memory 替换自研部分 | 保留 `ShellAgent` 与图，借用它的 tools / permissions / memory |
| 新增依赖 | 0（短期记忆可用 langgraph 自带 saver） | 19 个，含 4 个 IM 平台 SDK、textual、React TUI 前端资源 | 同 B（`openharness-ai` 是整体安装，无法只装子模块） |
| 对现有四形态 | 全部保留 | 基本要重写；从 DAG 换成 loop，Studio 可视化丢失 | 保留，但要写大量适配 |
| 安全边界 | 可渐进升级 | 必须推倒重做 | 需重做，且两套工具模型并存 |
| 可行性风险 | 低 | 高 | **中高**：`BaseTool` 依赖 `ToolExecutionContext` / `RuntimeBundle`，与 engine 耦合，单独剥离成本高 |
| 适用条件 | 想保留轻量、可控、可观测的架子 | 目标是做一个完整 CLI coding agent | 想复用工具箱但不换编排（实际耦合度需先验证） |

**推荐 A**，理由：两者定位不同；无环 DAG 与离线评测层是这个架子的既有优势；A 的依赖最轻、回滚最容易；且 OpenHarness 处于 0.1.x、2026-04 首发，接口仍在快速变动（详见 What's New 里的 v0.1.2 → v0.1.7 密集迭代），现在把核心架构绑上去风险偏高。

---

## 6. 分阶段迁移路径

### 阶段 0 — 对照评估（本次完成）
产出本报告；不改代码。确认项目定位、前提性冲突与优先级。

### 阶段 1 — 地基（低风险，不动安全模型）

目标：消除硬编码、补上短期记忆，能力面**保持不变**。

- 新增 `agent_shell/tools.py`：注册表项含 `name` / `description` / `input_model` / `handler` / `capability`，`self.tools` 与 `TOOL_ALLOWLIST` 都从注册表派生，删掉"safety 与 core 两处都要改"的约束。
- `ShellAgent.__init__` 接 `checkpointer`，`compile(checkpointer=...)`；`run()/chat()/stream()` 增加 `thread_id` 参数并透传 `configurable`。
- CLI `chat` 会话生成一个 thread_id；REST `ChatRequest` 加可选 `thread_id`；MCP `ask_agent` 加同名参数。
- 加消息窗口 / 裁剪策略，防止 `messages` 无限累积。
- 评测侧补多轮用例：第二轮能引用第一轮信息、thread 间状态隔离、超长会话不膨胀。

**验收**：现有 23 条用例全过；新增多轮用例通过；安全拦截用例的 `stage_calls` 仍为空（证明拦截路径不触发模型）。

### 阶段 2 — 能力治理（中风险，需先完成 P0-1 决策）

- 引入能力分级（只读 / 写入 / 执行 / 网络）与参数级规则（路径白名单、命令黑名单），加 `PreToolUse` / `PostToolUse` 钩子与审批回调。
- 先只开放 3–5 个**只读**工具（`Read` / `Glob` / `Grep` 类），验证权限链路，暂不开放写与 Shell。
- 保留 `safety.py` L1 作为快速前置拦截，两层并存。
- 评测侧补越权、误拦截、hook 执行顺序断言。

**验收**：越权用例被拦截且原因可断言；正常只读请求不受影响；所有拦截仍不触发模型调用。

### 阶段 3 — 架构级（高风险，可选，届时重新评估）

- provider adapter 抽象；长期记忆 store + 上下文压缩；任务与子智能体（优先用 LangGraph subgraph / `Send` 实现）；MCP client；多层配置与 `--dry-run` 式静态预演。
- 到这一步再重新回答"是否要换成 OpenHarness runtime"——此时两边的取舍才有足够信息判断。

**每阶段的"不做"边界**：阶段 1 不新增任何有副作用工具；阶段 2 不开放 Shell / 网络外发；阶段 3 之前不引入 `openharness-ai` 依赖。

---

## 7. 风险与待确认

1. **依赖膨胀**：`openharness-ai` 会拉进 19 个运行依赖，其中 slack / telegram / discord / lark-oapi 四个 IM SDK 与我们的 FastAPI 服务无关；`textual`、`prompt-toolkit`、`questionary` 与现有 typer CLI 重叠。pydantic 2.14.3 满足其 `>=2.0.0`，typer 0.28.0 满足 `>=0.12.0`，openai 3.46.0 满足 `>=1.0.0`，版本本身兼容。
2. **双栈并存**：它不含 langchain / langgraph，主用 `anthropic` SDK 与 Anthropic-compatible API；我们用 `ChatOpenAI` + `OPENAI_BASE_URL`。若网关只提供 OpenAI 协议，需确认它的兼容端点（README 提到 `OPENAI_BASE_URL` override 与多 provider profile，但未细说）。
3. **Python 版本**：要求 `>=3.10`，我们是 3.13.14，满足；但其 ruff / mypy target 是 py311，3.13 上可能有边角问题，集成前需实测。
4. **文档缺口**：`MEMORY.md` 默认路径、压缩阈值、`settings.json` 完整路径、hooks schema 均未写在 README，落地前必须读源码。
5. **上游稳定性**：0.1.x 阶段，2026-04 首发后两周内连发 v0.1.2 / v0.1.4 / v0.1.5 / v0.1.6 / v0.1.7，`BaseTool` 等扩展接口仍可能变动。
6. **许可证**：MIT，可商用可修改，无合规障碍。

---

## 8. 建议与下一步

1. 采用**方案 A**，从阶段 1 开始；它零新增依赖、可回滚，且不触碰现有安全边界。
2. 但在动工具层之前，先定 **P0-1**：这个架子最终要不要开放有副作用的工具？答案不同，阶段 2 的设计完全不同。
3. 保留现有 `harness.py` / `evals/`，OpenHarness 没有 evals 子系统，替换会 capability 倒退；后续仅做改名以免概念混淆。
4. 若后续想验证方案 C，建议先做一个**只读的技术刺探**：单独 `pip install openharness-ai` 到隔离 venv，试着 `from openharness.tools.base import BaseTool` 并实例化一个不依赖 `RuntimeBundle` 的最小工具，确认解耦成本，再决定是否混合。

---

## 附录 A：信息来源

| 内容 | 来源 |
| --- | --- |
| 子系统划分、43 工具、权限模式、hooks、dry-run、What's New | `https://github.com/HKUDS/OpenHarness` README |
| `requires-python`、19 个依赖、hatchling、CLI 入口、MIT | `raw.githubusercontent.com/HKUDS/OpenHarness/main/pyproject.toml` |
| 版本 0.1.9、许可证、可作为库 import 的扩展示例 | `https://pypi.org/project/openharness-ai/` |
| 本地版本、行数、依赖、文件清单、图拓扑、记忆现状 | 本地实测（`.venv/Scripts/python.exe`、`wc -l`、`agent_shell/*.py`） |

## 附录 B：术语对照

| 本报告用语 | py-agent-shell | OpenHarness |
| --- | --- | --- |
| 核心层 | `ShellAgent` / `core.py` | `engine/`（QueryEngine、RuntimeBundle） |
| 编排层 | `StateGraph` 五节点 DAG | agent loop + `coordinator/` + `tasks/` |
| 工具层 | `add` / `current_time` + `TOOL_ALLOWLIST` | `tools/`（43 个）+ `BaseTool` |
| 记忆层 | 无（Studio 服务端 checkpoint 不算） | `memory/` + `prompts/` + auto-compaction |
| 安全 | `safety.py` L1 | `permissions/` + `hooks/` |
| 评测 | `harness.py` + `evals/cases.json`（自研） | 无，仅 pytest / E2E |
