---
ref_bases:
  - .venv/Lib/site-packages/openharness
---

# Super-Harness 设计 v0.3：基于 OpenHarness 的自有发行版

> 日期：2026-11-16
> 对象：`D:/agent/py-agent-shell`；底座 `openharness-ai==0.1.9`（本地 `.venv` 实测源码）
> 性质：**设计文档**；实施进度见下方状态
>
> **实施状态（2026-11-16）**：**§6 D 线 v1 已落地** —— `workbench/docs.py`（分块 / 索引 /
> 目录 / 取节 / BM25 检索 / 引用校验）+ 5 个工具 + `wb.cmd docs` 子命令，实测文档库
> token 从 33156 降到 3390（省 90%），22 条离线自测全过。T / S / P / M / Q 五条线仍是设计。
> 目标函数：**性能 / 安全 / 减少 token**（v0.3 增补：文档、多波模型、工具速度三条线）

> **版本说明**
> - v0.1 把 "super-harness" 理解成「统一执行内核」，已被需求澄清取代；其中源码核实的安全发现（`WORKBENCH_LLM=1` 时人员闸门被绕过）并入本文 §4 S-3。
> - v0.2 基于 0.1.9 实读源码，建立 T / S / P 三条线。
> - **v0.3（本文）新增三条线**：§6 **D 线**（文档优化）、§7 **M 线**（多波模型联动）、§8 **Q 线**（工具处理速度）。

---

## 0. 一句话定位

**不重写、不全量换、不做统一内核**：以 `openharness-ai` 0.1.9 为底座，做一个**自有发行版 Super-Harness**，只改六件事——把每轮请求的固定 token 开销砍下来、把权限判定的漏洞补上、把热路径的重复计算消掉、把文档从「整篇硬塞」改成「按需取节」、把单模型单波改成「按波次分工的多模型联动」、把工具调用的固定开销压掉。

对外保持 `BaseTool` / `ToolResult` / `ToolRegistry` 契约不变，让 `workbench/` 已注册的 19 个工具**零改动**继续跑。

`super` = 更省、更严、更快，不是更多功能。

---

## 1. 事实基线：源码里的真实热点

全部来自本地 `.venv/Lib/site-packages/openharness/` 实读，行号可直接复核。

### 1.1 Token（收益最大的一条线）

| # | 事实 | 位置 | 后果 |
| --- | --- | --- | --- |
| T1 | 每轮请求 `tools=context.tool_registry.to_api_schema()`，**全量**注入所有工具 schema，且每轮重新跑 `model_json_schema()` | `engine/query.py:733`、`tools/base.py:78-80` | 43 个工具的 schema 每轮都发；N 轮对话 = N 倍固定开销 |
| T2 | `estimate_message_tokens(messages)` **只统计 messages**，不含 system prompt 和 tools schema | `services/compact/__init__.py:116-131` | 压缩账本系统性低估，触发滞后 |
| T3 | `get_context_window()` 只认 `opus/sonnet/haiku`，其余一律返回 **200_000**；`AUTOCOMPACT_BUFFER_TOKENS=13_000`、reserved=20_000 → 阈值 167k | `services/compact/__init__.py:1041-1068, 55` | Workbench 用 `gpt-4o-mini`（128k）：**主动压缩永远不会先于上下文溢出触发**，只能等 `prompt too long` 后走 reactive compact（`query.py:766`） |
| T4 | token 估算为 `(len(text)+3)//4`，只乘 4/3 padding | `services/token_estimation.py:6-10` | 中文 / JSON / 代码严重低估（中文实际约 1–1.3 token/字，即低估 3–5 倍），项目恰是中文场景 |
| T5 | system prompt 拼装包含：skills 全表 + delegation 段 + CLAUDE.md + local rules + 3 个 `content[:12000]` 上下文文件 + memory（每条 `[:8000]`） | `prompts/context.py:127-166` | 静态前缀巨大，且 OpenAI 兼容路径**没有任何 prompt caching 标记**（`api/openai_client.py:279-297`） |
| T6 | 工具输出按**字符**截断：inline 默认 16_000、preview 3_000 | `services/tool_outputs.py:10-11`、`engine/query.py:523-552` | 16_000 中文字符可能是 16k+ token，完全不设防 |
| T7 | `tool_search` 只是返回「名字 + 描述」的纯文本，**不改变注入的工具集合** | `tools/tool_search_tool.py:16-38` | 有"按需发现"之名，无按需注入之实 |
| **T8** | 上下文文件是**无条件整段截断**进 system prompt，不看任务是否需要、不看截断点是否落在代码块/表格中间 | `prompts/context.py:127-135` | 3 个文件 × 12k 字符 ≈ 每轮 1.5–3 万 token 的无效前缀；这是 §6 D 线的直接动因 |

### 1.2 性能

| # | 事实 | 位置 |
| --- | --- | --- |
| P1 | 每轮重算 43 个 Pydantic schema，再由 `_convert_tools_to_openai()` 全量转换 | `query.py:733`、`api/openai_client.py:282` |
| P2 | 每轮全量 messages 重新序列化为 OpenAI 格式，无增量、无请求体复用 | `openai_client.py:281` |
| P3 | `build_runtime_system_prompt()` 每次调用都 `load_skill_registry()` 扫盘、读 CLAUDE.md、读 3 个上下文文件、`find_relevant_memories()` 磁盘检索；`ui/runtime.py` 至少 4 处调用它并 `set_system_prompt()` | `prompts/context.py:107-164`、`ui/runtime.py:573/606/639` |
| P4 | 权限判定每次双重循环：2 种路径形式 × 10 条敏感模式 + 全部 `path_rules`，全是 `fnmatch` 字符串匹配 | `permissions/checker.py:88-117` |
| P5 | 指数退避重试（`MAX_RETRIES`）会重发**完整**请求体，不做前缀复用 | `api/openai_client.py:251-274` |
| **P6** | **多工具调用已被并发执行**（`asyncio.gather`），但单工具固定开销串行且重复 | `query.py:830-838`、`875-926` |
| **P7** | 每次工具调用都跑一次 `input_model.model_validate()`，并对 `is_read_only()` 求值后传给 checker | `query.py:905`、`921-926` |
| **P8** | 外部只读 SQL **每次查询新建连接**（SQLite `mode=ro` / Postgres `psycopg.connect`），用完即关 | `workbench/db.py:221-227`、`233-234` |

### 1.3 安全（其中 S1 是明确的优先级 bug）

| # | 事实 | 位置 | 后果 |
| --- | --- | --- | --- |
| **S1** | `allowed_tools` 命中后**直接 `return allowed=True`**，排在路径规则（109 行）与 `denied_commands`（120 行）**之前** | `permissions/checker.py:105-106` | 白名单工具可绕过命令黑名单与路径 deny 规则。Workbench 的 `_SAFE_WRITES` 有 7 个白名单工具，全部适用 |
| S2 | 命令黑名单用 `fnmatch.fnmatch(command, pattern)` 整串匹配；且 `PermissionSettings` 默认 `denied_commands=[]`、`path_rules=[]` | `checker.py:120-126`、`config/settings.py:50-57` | 挡不住多语句、`;`、`&&`、换行、`$(...)`、大小写/编码变形；开箱即无黑名单 |
| S3 | `SENSITIVE_PATH_PATTERNS` 是字符串 fnmatch，`_policy_match_paths()` 只做 `rstrip("/")`；注释声称 "fully-resolved absolute path"，实际**没有 `resolve()`、没有符号链接处理、没有 Windows 大小写归一** | `checker.py:18-37, 159-169` | `..`、符号链接、大小写变体可绕过凭证路径保护 |
| S4 | `is_read_only()` 由工具自己声明，`BaseTool` 默认 `False`；一旦误判为 `True`，DEFAULT 模式直接放行 | `tools/base.py:46-49`、`checker.py:133-134` | 写操作可借 read-only 声明绕过确认 |
| S5 | `permission_prompt` 是外部回调、无 fail-closed 默认；Workbench 集成里 `auto_approve()` **恒返回 True** | `query_engine.py:35`、`workbench/engine.py:319-320` | 审批形同虚设；叠加 v0.1 的发现：`_run_llm()` 直接把裸 registry 交给 QueryEngine，人员身份闸门整条被绕过 |
| S6 | 工具结果回灌模型前只截断、**不脱敏** | `query.py:523-552` | 密钥 / PII 可直接进入上下文与日志 |
| S7 | 上游无结构化审计（Workbench 自建 `audit` 表）；决策无 `rule_id`、无 run 关联 | — | 无法回放、无法归因、无法做越权回归 |

### 1.4 模型侧（v0.3 新增事实）

| # | 事实 | 位置 | 后果 |
| --- | --- | --- | --- |
| **M1** | 模型是 **engine 级单值**：`QueryEngine` 只在 `__init__` 收一个 `model`，`set_model()` 仅影响**后续轮次**，一轮内部无法换模型 | `query_engine.py:29, 44, 101-103` | 想做「小模型预处理 + 强模型推理」必须改 `QueryContext` 构造，否则只能轮间切换 |
| **M2** | `QueryContext` 在 `submit_message()` 里一次性构造，`model=context.model` 直接透传给 api_client | `query_engine.py:165-180`、`query.py:673, 729` | 波次切换需要重建 context；最小改法是让 `QueryContext` 持一个 `resolve_model()` |
| **M3** | 多模态能力已有判定函数，但只用于决定「要不要走图转文兜底」，**没有用于模型选路** | `api/provider.py:175-186` | 可以把「模型能否吃图」纳入波次路由条件 |
| **M4** | 压缩摘要用的是**同一个** api_client 与 model，没有便宜的摘要模型通道 | `services/compact/__init__.py`（摘要调用段） | 压缩本身可能很贵；抽摘要应该走小模型（§7 W1） |

---

## 2. 发行版形态（前提决策，先看这节）

三种做法，推荐 **A**：

| | A. 瘦核心 vendor（推荐） | B. 全量 git fork | C. pip 依赖 + 补丁层 |
| --- | --- | --- | --- |
| 做法 | 把 `engine/` `tools/base.py` `permissions/` `services/compact/` `services/tool_outputs.py` `api/` 纳入自有包 `super_harness/core/`，改 import | 复制整个上游仓库，改名发布 | 保持 pip 依赖，用子类 / 组合 / monkey patch 覆盖 |
| 改动自由度 | 高（能改 S1 这类内部逻辑） | 最高 | 低（S1/S2 要整体替换 checker，patch 很脆） |
| 上游升级 | diff 6 个目录 | 全量 merge，0.1.x 迭代密集时痛苦 | 自动跟随，但易被 breaking change 打断 |
| 附带负担 | 无 CLI / TUI / 10 个 IM channel / 43 工具 | 全背过来 | 19 个运行依赖照旧（含 4 个 IM SDK） |
| 契约兼容 | 显式保持 `BaseTool` 等签名 | 需全局改名 | 天然兼容 |

**推荐 A 的理由**：本项目实际只用到 5 类集成（`BaseTool` / `ToolResult` / `ToolRegistry` / `PermissionChecker` / 可选 `QueryEngine`，见 `docs/workbench.md` 第 3 节）。上游的 CLI、textual TUI、channels、43 个内置工具全是负担；把它们排除掉，本身就是一次 token 与启动性能的瘦身。同时 A 能真正修掉 S1 这种函数内部优先级问题，C 做不到。

**记录 fork point**：vendor 时写明上游版本 `0.1.9` + 来源路径 + 纳入目录清单 + MIT 许可声明，便于日后 diff。

**另需拍板**：是否保留上游 43 个内置工具。若不保留，只把 Workbench 的 19 个工具注册进新内核，工具 schema 开销直接少一个数量级；若保留，仍可用 §3 T-1 的两级注入控制。本文按**不保留**（只留项目自有工具）写。

---

## 3. 优化设计 —— T 线：减少 token

按收益 / 风险排序，前三条是主线。

### T-1 两级工具注入（最大收益）

把 `ToolRegistry` 从「全量扁平」改成「常驻 + 按需」：

```python
class ToolRegistry:
    def register(self, tool: BaseTool, *, core: bool = False) -> None: ...
    def activate(self, names: Iterable[str]) -> None: ...   # tool_search 命中后置为活跃
    def active_api_schema(self) -> list[dict]: ...           # 只返回 core + 已激活
```

- `core_tools` 建议 ≤ 8 个：高频只读 + 必要的写工具；其余走 `tool_search` → `activate` → 下一轮注入。
- `engine/query.py:733` 改为 `tools=context.tool_registry.active_api_schema()`。
- **必须处理**：激活状态要随会话走，压缩后不能丢（写进 `CompactAttachment`，上游已有 `_extract_discovered_tools` / `MAX_DISCOVERED_TOOLS=12` 的现成挂钩，`services/compact/__init__.py:68, 392-402`）。
- 预计固定 schema token 下降 **70–85%**（43 → 8~12 个）。

### T-2 schema 与前缀缓存（一举两得，同时解决 P1/P2）

- `BaseTool.to_api_schema()` 改成缓存属性；`ToolRegistry` 维护 `version`，只在 `register/unregister/activate` 时失效。
- `_convert_tools_to_openai()` 结果按 `(registry.version, schema_format)` 缓存。
- 把 **system prompt + core tool schema** 组成稳定前缀：Anthropic 路径加 `cache_control: ephemeral`；OpenAI 兼容路径依赖网关的自动前缀缓存（不臆造参数），但**必须保证前缀逐字节稳定**——所以 `prompts/context.py` 里的动态内容（相关记忆、时间戳）要移出前缀、放到末尾的 user message。
- 修正 T5：`3 × 12000` 与 `N × 8000` 字符的硬塞改为**按 token 预算裁剪**，超预算只留摘要（具体见 §6 D-1/D-2）。

### T-3 修正压缩账本（修 T2/T3/T4 三个 bug）

```python
# 新增：预算是"整个请求"，不是"只有 messages"
request_tokens = (
    estimate(system_prompt) + estimate(serialize(active_tools))
    + estimate_message_tokens(messages)
)
```

- `get_context_window()` 改成显式模型表 + 配置覆盖；**未知模型默认 32k 而不是 200k**（fail-safe）。
- token 估算改为分层：ASCII 约 `/4`、CJK 约 `1.0~1.3/字`、JSON 符号加权；再用 provider 回传的真实 `prompt_tokens` 做 EWMA 校准系数，避免估算漂移。
- 阈值 = `window - reserved_output - buffer`，并额外设「距上限还有 X token 就提前 microcompact」。
- 验收指标：**主动压缩触发次数 > 0，reactive compact 次数 = 0**（当前正好相反）。

### T-4 工具输出按 token 截断 + 去重

- `services/tool_outputs.py` 的 `inline_chars` / `preview_chars` 换成 `inline_tokens` / `preview_tokens`，中文按 1 token/字估。
- 历史里**同一资源的重复结果只保留最新一份**（同一文件路径 / 同一 SQL / 同一 grep pattern），旧结果替换为占位符。
- `DEFAULT_KEEP_RECENT=5` 改为按 token 预算动态决定，不必等 167k 阈值。

### T-5 microcompact 前置

不等自动压缩阈值：每轮结束后若 `request_tokens > soft_budget`，先做零成本 microcompact（清旧 tool result），再考虑 LLM 摘要。上游 `microcompact_messages()` 已可用，只需改触发时机。

---

## 4. 优化设计 —— S 线：安全

### S-1 重写 `PermissionChecker.evaluate()` 的判定顺序（最高优先级）

现状顺序有 bug（白名单提前 return）。改为**单向流水线，硬拒绝永远在前**：

```
1 敏感路径      Path.resolve() + Windows 大小写归一 + 符号链接解析 → 前缀树 O(1)
2 工具 deny     denied_tools
3 参数级规则    命令语义解析、路径规则、SQL 校验（复用 workbench/db.py::ExternalDB.validate）
4 capability    read / write / execute / network（注册时声明，不靠工具自报）
5 模式判定      PLAN / DEFAULT / FULL_AUTO
6 白名单        allowed_tools 仅作为 "免人工确认"，不能跳过 1–5
7 默认          deny（fail-closed）
```

- 命令拒绝从 `fnmatch` 整串改为：先按 `; && || \n $(` 等切分语句，逐条做词边界 + 归一化小写匹配；拒绝「多语句但声明只读」。
- `allowed_tools` 语义改为 `auto_approve_tools`，明确它不豁免检查。
- 每次判定返回 `rule_id`，供审计与用例断言。

### S-2 capability 不再信任工具自报

- 注册时声明 `capability`，并由 `ToolRegistry` 做一致性校验：声明 `read` 的工具禁止注册写类 handler。
- 保留 `is_read_only()` 作为参数级细化，但**不能把 capability 从 write 降级成 read**（只能升不能降）。
- 补一条注册期自检用例：遍历 19 个工具，断言 capability 与实现一致。

### S-3 fail-closed 审批 + LLM 路径统一闸门

- `permission_prompt=None` → 默认拒绝需确认的操作，而不是放行。
- 提供显式 `ApprovalPolicy`；Workbench 的 `auto_approve()` 改为按 capability 白名单放行，删除恒 `True`。
- **把 PersonaAgent 的三道闸门下沉到判定层**（v0.1 的发现）：无论 rules 还是 LLM 路径，工具调用都经同一个 `GuardedRuntime`；`QueryEngine` 拿到的是包装过的 registry，而不是裸 `runtime.registry`。
- 这条是 **v0.1 设计里唯一保留并移用过来的部分**，其余统一内核暂不做。

### S-4 输出侧 DLP + 结构化审计

- 工具结果回灌前做密钥 / PII 脱敏（复用 `agent_shell/safety.py` 的输出脱敏正则，保持一致），再按 T-4 截断。
- 审计字段：`run_id / actor / tool / capability / args_hash / decision / rule_id / latency_ms / tokens`，落 SQLite；与 `workbench/data/workbench.db` 的 `audit` 表对齐，不另起存储。
- 越权回归用例：S1–S5 各一条，**全部离线、不调模型**，接 CI 退出码。

---

## 5. 优化设计 —— P 线：性能

| 改动 | 落点 | 备注 |
| --- | --- | --- |
| schema / OpenAI 转换缓存 | T-2 已覆盖 | 同时是最大的 CPU 节省 |
| system prompt 构建缓存 | `prompts/context.py` | 按 `(cwd, CLAUDE.md/skills/rules/memory 的 mtime)` 失效，避免每次 `set_system_prompt` 全盘扫 |
| 权限规则预编译 | `permissions/checker.py` | `fnmatch` → 预编译正则 / 前缀树；见 §8 Q-2 |
| 请求体复用 | `api/openai_client.py` | 重试时复用已序列化前缀，不重算 |
| 工具执行并发 | **已具备，不需要改** | `query.py:830-838` 已是 `asyncio.gather`；真正的开销见 §8 |
| 外围瘦身 | 形态 A 已覆盖 | 不加载 CLI / TUI / channels / 43 内置工具 |

> v0.2 把「并行工具执行」列为待核实项，v0.3 已核实：**上游已是并发**，这一项从优化清单移除，改为 §8 的固定开销治理。

---

## 6. 优化设计 —— D 线：文档优化

**问题定义**：文档是当前 token 的最大输入源，也是处理最粗糙的对象。`prompts/context.py:127-135` 对每个上下文文件无条件 `content[:12000]` 进 system prompt——不判断任务是否需要、不保证截断点落在语义边界、不区分「目录」与「正文」。3 个文件就是每轮 1.5–3 万 token 的固定前缀，且每轮重发。

**目标**：把「读整篇」改成「看目录 → 按需取节」，把文档当**可寻址资源**而不是字符串。

### D-1 文档准入分级（Admission）

进入上下文的文档必须先过一道分级，按 token 预算决定形态：

| 级别 | 条件 | 进上下文的内容 | 预算上限 |
| --- | --- | --- | --- |
| `inline` | ≤ 1.5k token 且与当前任务强相关 | 全文 | 占 system prompt ≤ 10% |
| `indexed` | 1.5k–20k token | 只放 **TOC + 每节一句话摘要 + token 数** | ≤ 600 token |
| `retrieved` | > 20k token 或相关性不确定 | 不放正文，只注册到 DocStore，等工具检索 | 0 |
| `excluded` | 二进制 / 无法解析 / 命中敏感路径 | 只放文件名与不可读原因 | 0 |

- 相关性判定先用**规则**（文件名命中、`README`/`AGENTS`/`design` 优先、最近修改时间），不调模型；只有边界情况才进 §7 的 W1（小模型）。
- 总预算：`doc_section_budget = min(0.15 × window, 24k)`，超出时按级别从低到高降级（`inline` → `indexed` → `retrieved`）。
- 对齐 T5：把 `content[:12000]` 的硬截断替换成这条准入逻辑；截断只作为最后兜底，且必须落在段落边界。

### D-2 DocStore：结构化分块 + TOC 索引

不按字符切，按**语义层级**切：

```python
@dataclass(frozen=True)
class DocChunk:
    doc_id: str            # 相对路径的稳定 hash
    heading_path: tuple[str, ...]   # ("3. 优化设计", "3.2 T-2 ...")
    level: int             # 标题层级
    byte_range: tuple[int, int]
    token_count: int
    content_hash: str
    kind: Literal["prose", "code", "table", "list"]
```

- 切分规则：Markdown 按 `#` 层级；代码文件按顶层符号（`def` / `class` / `func`）；纯文本按空行段落。**代码块与表格不切开**（这是现在 `[:12000]` 最容易造成的破坏）。
- 每个 chunk 保留 `parent_heading`，检索到子节时可回退父节补上下文。
- 对外只暴露三个工具（替代「读整篇」）：

| 工具 | 输入 | 输出 | 典型 token |
| --- | --- | --- | --- |
| `doc_toc` | `doc_id` 或路径 | 标题树 + 每节 token 数 + 一行摘要 | 100–400 |
| `doc_section` | `doc_id`, `heading_path` | 该节正文（按预算截断到语义边界） | 300–2k |
| `doc_search` | `query`, `k`, `budget` | 命中节 + `heading_path` + 片段 | 500–2k |

- 关键收益：一份 12k 字的设计文档，从「每轮 12k 字符」变成「首轮 300 token 目录 + 实际只取 2 节 ≈ 1.5k token」，**单文档省 80%+**。

### D-3 增量索引与失效

- 失效键：`(path, mtime_ns, size, sha1(head 64KB + tail 64KB))`；只重算变动文件的变动 chunk（用 chunk 级 `content_hash` 对比）。
- 索引落**现有** `workbench/data/workbench.db`，新增 `doc_chunks` / `doc_meta` 两表；不新建存储、不引新依赖。
- 与现有代码空间向量化共用一套 chunk 表结构，用 `kind` 区分 `code` / `doc`；embedding 列可空（无 embedding 时走 D-4 的 BM25 路径）。
- 索引构建是**离线命令**（`wb.cmd docs index`），不进请求路径；首次构建允许慢，之后靠增量。

### D-4 检索：混合召回，零新依赖

- 有 embedding：`0.6 × 向量余弦 + 0.4 × BM25`；无 embedding：纯 BM25（纯 Python 约 120 行，倒排 + 标题加权）。
- **标题命中权重 ×1.8**：中文文档里章节名往往就是最强的语义信号。
- 返回按 `budget` 裁剪：优先整节，预算不足时返回首段 + 末段 + 省略标记，不返回半个代码块。
- 查询改写交给 §7 的 W1（小模型一次调用产出 3 条检索式），失败则用原句 + 标题词回退。

### D-5 输出侧：长文档生成走「大纲 → 分节」

现在生成长文档是一次请求写到 `max_tokens` 截断，且每轮重发全文。改为：

```
1 outline  产出 TOC（每节目标 token + 要点）        ← 一次小请求
2 sections 逐节生成，每节独立请求，只带 TOC + 前节摘要  ← N 次小请求
3 stitch   拼接 + 引用校验 + 目录回填               ← 零模型调用
```

- 每节结果按 `(doc_id, heading_path, 依赖的输入 hash)` 缓存，同一 run 内重生成直接命中。
- 好处：不受单次 `max_tokens` 限制；上下文里永远只有「TOC + 当前节」，不会随文档变长而线性膨胀。

### D-6 引用可校验

- 文档里所有 `path:line` / `path#heading` 引用，在写盘前做存在性校验：行号越界降级为文件级引用，路径不存在则标 `⚠️ 未校验`。
- 这条直接服务项目自身 `docs/`：现在手写的行号引用会随代码漂移。
- CI 加一个 `wb.cmd docs verify`，只在文档变更时跑。

### D-7 项目文档工程（附带，成本很低）

- `docs/*.md` 加 front-matter：`status / owner / last_verified_commit`；CI 检查超过 30 天未验证的文档并列出。
- 代码块支持 `<!-- verify: path/to/file.py -->` 标记，CI 抽取做语法检查，防止文档里的示例代码腐烂。
- 这一条与运行时无关，但和 D-6 共用校验器。

---

## 7. 优化设计 —— M 线：多波模型联动

**先明确解读**。「多波模型联动」按主流的三种理解，本文取 (a) 为主线，(b) 作为波次内的一种能力纳入，(c) 明确不做：

| 解读 | 内容 | 本文处理 |
| --- | --- | --- |
| **(a) 多模型分波次协作** | 路由 / 预处理 / 主推理 / 校验 / 成文，各用不同档位的模型 | **主线，§7.1–7.5** |
| (b) 多模态 | 图文混合输入，视觉模型参与 | 作为 W1 的一种输入处理器，§7.6 |
| (c) 多轮反思（self-refine 循环） | 同一模型反复自我批评 | **不做**：延迟与 token 双增，收益不稳定；由 W3 单次校验替代 |

**现有约束（M1/M2 已核实）**：`QueryEngine` 的 model 是 engine 级单值，`set_model()` 只影响后续轮次；`QueryContext` 在 `submit_message()` 里一次性构造。所以波次切换**不能靠现有 API 直接做到一轮内切换**，需要一处最小改动。

### 7.1 波次划分

| Wave | 职责 | 模型档位 | 可见工具 | 预算占比 | 是否进主历史 |
| --- | --- | --- | --- | --- | --- |
| **W0 Route** | 判任务类型 / 难度 / 是否需要检索 / 是否需要多模态 | 最小模型或纯规则 | 无 | 3% | 否 |
| **W1 Prepare** | 查询改写、文档选节（D-4）、图片转文字、上下文压缩 | 小模型 | 只读检索类 | 12% | 否，只产出结构化产物 |
| **W2 Reason** | 主工具循环（就是现在的 `run_query`） | 强模型 | core + 已激活 | 65% | **是** |
| **W3 Verify** | 结果校验、引用核对、越权自检、长输出压成要点 | 中模型 | 只读 | 10% | 否，只回注结论 |
| **W4 Compose** | 汇总成文 / 结构化输出（配合 D-5 分节） | 中模型 | 无 | 10% | 否 |

**设计要点**：W0/W1/W3/W4 **都不进主对话历史**，只把结构化产物（`TaskSpec` / `RetrievalPlan` / `Verdict` / `SectionDraft`）注入 W2 或最终输出。这样小模型的啰嗦话不会污染上下文——否则「多波」会变成「多花 token」。

### 7.2 最小侵入的实现形状

不改 `run_query` 主循环，只在 `QueryEngine` 外面包一层，并给 `QueryContext` 加一个模型解析器：

```python
# 唯一需要动上游的两行（query.py:673 / 729）
- model=context.model,
+ model=context.resolve_model(),

# QueryContext 新增（默认行为不变）
def resolve_model(self) -> str:
    return self.model_provider() if self.model_provider else self.model
```

```python
class WaveRunner:
    def __init__(self, engine: QueryEngine, plan: WavePlan, clients: ModelRegistry): ...

    async def submit(self, user_input: str) -> AsyncIterator[StreamEvent]:
        spec = await self._w0_route(user_input)          # 规则优先，边界才调小模型
        prep = await self._w1_prepare(user_input, spec)   # 检索/选节/图转文
        self.engine.set_model(self.plan.model_for("W2"))
        self.engine.set_api_client(self.clients.client_for("W2"))
        async for ev in self.engine.submit_message(prep.compose_prompt()):
            yield ev
        verdict = await self._w3_verify(...)              # 只读校验，失败降级为提示
        yield self._w4_compose(...)                       # 或交给 D-5 分节
```

- 波次切换用**已有的** `set_model()` / `set_api_client()`（`query_engine.py:101-107`），不新增 engine 内部逻辑。
- W2 内部多轮工具循环完全不动，仍是 `run_query`。
- `WavePlan` 与 `ModelRegistry` 走配置（`waves.yaml` + 现有 profile 体系），默认 `waves.enabled=false`。

### 7.3 三条真正省 token 的路径

多波本身不省 token（多调了 3 次模型），只有下面三条成立时才省：

1. **W1 选节替代 W2 读整篇**（与 D 线咬合）：强模型不再拿到 12k 字文档，只拿到 1.5k 的命中节 → 省的是 W2 的输入，且 W2 单价最高。这是最大头。
2. **W1 做压缩替代「压缩也走强模型」**（修 M4）：上游压缩摘要目前用同一个 model，改走小模型；长会话里压缩调用次数不少。
3. **W3 把长工具输出压成 3 条要点**再回注：避免长结果留在历史里被每轮重发。

**硬约束**：每条多波路径必须在离线回放里证明「相同用例，多波总 token < 单波总 token，且断言全过」，否则该波默认关闭。多波不是默认开启，是按用例开启。

### 7.4 预算与降级

- 总预算 `B` 由 `window - reserved_output` 推出；按 §7.1 比例分配，每波硬上限 = 分配额 × 1.5。
- 每波结束回填真实 usage；某波超支 → **下一轮该波降档**（不中断当前请求）。
- 强模型不可用 / 超时 → W2 降到中档，同时把 W3 预算提高（用自检补质量），并在输出里标注 `degraded=true`。
- W0 命中缓存（同一 run 内相同问题前缀）→ 直接跳过 W0，省一次调用。

### 7.5 质量闸门

多波最大的风险是**质量下降但没人发现**。三道闸：

1. **结构化产物强约束**：W0/W1/W3 的输出必须是 JSON schema 校验通过的对象，解析失败就退化为「跳过该波」，绝不让半截文本进 W2。
2. **A/B 离线对比**：同一批用例跑单波 vs 多波，对比「断言通过率 / 总 token / 总延迟 / 成本」；只有三项里至少两项改善且通过率不降才启用。
3. **可关可灰度**：`waves.enabled` + `waves.only_for=["doc_qa", "long_doc"]` 白名单，按意图类型逐步放开。

### 7.6 多模态作为 W1 的能力

- 用 `is_model_multimodal(model)`（`api/provider.py:175-186`）判定 W2 能否直接吃图：
  - **能** → 图片走 W2 的 image block，但先降采样（长边 ≤ 1536）并限制每请求 ≤ 3 张。
  - **不能** → W1 调图像转文字工具，产出结构化描述（表格转 Markdown、图表转「标题 + 轴 + 关键数值」）再进 W2。
- 文档场景串联：扫描件 PDF → W1 版面分析/OCR → 结构化 Markdown → D-2 分块 → 后续按节检索。这样「文档线」和「多波线」在 W1 汇合，不是两套并行系统。
- 成本保护：单请求图片 token 计入 W2 预算，超预算自动降级为「只给图注、不给图」。

---

## 8. 优化设计 —— Q 线：工具处理速度

**先纠正一个前提**：多工具调用**已经并发**（`query.py:830-838`，`asyncio.gather` + `return_exceptions=True`）。所以不要再去"优化并行度"，单工具调用是顺序流式（这是为了即时反馈，合理保留）。

真实瓶颈是两类：**(1) 每次调用的框架固定开销；(2) 工具内部的重复 IO。**

### Q-1 外部 DB 连接复用（已确认的浪费，收益最直接）

`workbench/db.py:221-227`：每次只读 SQL 都 `sqlite3.connect(f"file:{path}?mode=ro")` 然后 `close()`；`233-234` 每次 `psycopg.connect`。

- SQLite 只读：per-thread 连接缓存（`threading.local`），`check_same_thread=False`，加 `PRAGMA query_only=ON`；连接失效（文件被替换）时重建。
- Postgres：thread-local 单连接 + `SELECT 1` 健康检查；不引 `psycopg_pool` 依赖。
- 若底层文件确定不变，可加 `immutable=1` 让 SQLite 跳过锁检查（**仅在索引构建后、文件只读时启用**）。
- 预计：单次 SQL 工具调用省 **3–8ms**（SQLite）/ **20–60ms**（远端 PG）。

### Q-2 权限判定缓存（run 内）

- 键：`(tool_name, canonical_args_hash, policy_version, actor)`；值：`Decision`。
- 作用域：**仅在单次 run 内**（`run_id` 维度），不跨 run、不落盘——身份与策略可能变，跨 run 缓存会变成越权漏洞。
- 配合 S-1 的规则预编译：敏感路径前缀树 O(1)、命令黑名单联合正则一次匹配。
- 目标：`permission_check_us` p99 < 200µs（当前每次约 2 层循环 × 10 条 fnmatch）。

### Q-3 只读工具结果幂等缓存

- 同 run 内 `(tool_name, canonical_json(args))` 命中直接返回上次结果，附 `_cached: true`。
- 只对 `capability=read` 且 `cacheable=True` 开启：`db_query` / 文件读 / `grep` / `glob` / `code_search` 适用；`current_time`、任何写工具**不适用**。
- 依据：多轮纠错时 LLM 重复查同一 SQL / 同一文件的比例很高；这类重复是纯浪费。
- 缓存条目计入 T-4 的 token 预算，不额外膨胀。

### Q-4 校验与 schema 的固定开销

- `query.py:905` 每次 `input_model.model_validate(tool_input)`：保留校验（安全），但
  - 给高频工具加**快速路径**：当 args 形状与上次同工具成功调用一致时跳过完整校验；
  - 去掉 `input_model` 里不必要的 `field_validator`（纯格式化类的移到 handler）。
- `to_api_schema()` 与 `_convert_tools_to_openai()` 复用 T-2 的版本化缓存。
- 目标：框架开销（不含工具本体）降到 **< 1ms/次**。

### Q-5 序列化与截断顺序

- 现状：先把整个结果 `json.dumps` → 再按字符截断（`query.py:523-552`）。大结果等于「序列化了 100%，只用 10%」。
- 改为：先估算条数/字符 → 只序列化前 N 条 → 追加 `…truncated, total=N`。
- 大结果（> 200 条）默认返回聚合视图（`count` + `top-k` + 分组统计），需要明细时由模型显式再查。

### Q-6 检索类工具的子进程与重复扫描

- `grep` / `glob` 若走子进程 ripgrep，每次启动 ~10–30ms；改为进程内遍历 + **目录树缓存**（按目录 mtime 失效），大仓库收益明显。
- 代码向量检索：确认 embedding 是否每次重算；若无缓存则加 LRU（键 = `(文件 hash, 模型名)`），有则加容量上限。
- `code_index` 类工具避免每次重建全量索引，改增量（与 D-3 同一套失效逻辑）。

### Q-7 超时与快速失败

- 每工具加 `timeout_ms`（检索类默认 5s、DB 10s、写操作 30s），用 `asyncio.wait_for` 包住。
- `gather(return_exceptions=True)` 已有，但**没有超时**：一个卡住的工具会拖住整轮。加超时后返回结构化错误 `{"error": "timeout", "tool": ..., "elapsed_ms": ...}`。
- 超时的工具自动降级：本轮不再自动重试，由模型决定是否换参数重试。

### Q-8 速度验收指标

| 指标 | 目标 |
| --- | --- |
| `tool_overhead_ms`（框架开销，按工具分桶） | p95 < 2ms（不含工具本体） |
| `permission_check_us` | p99 < 200µs |
| `tool_cache_hit_rate`（Q-3） | 长会话 > 25% |
| `db_connect_ms` | SQLite < 0.5ms（复用后）、PG < 5ms |
| `tool_timeout_rate` | 记录基线，优化后不升 |

---

## 9. 度量先行：没有基线就没有优化

**阶段 0 必须只做测量、不改行为**。新增 `RunMetrics`，每轮记录：

| 指标 | 来源 |
| --- | --- |
| `prompt_tokens` / `cached_tokens` / `output_tokens` | provider usage（离线用 fake client 注入可控数值） |
| `system_prompt_tokens` / `tools_schema_tokens` / `messages_tokens` | 本地分层估算 |
| `doc_tokens` / `doc_sections_loaded` / `doc_admission_level` | **D 线新增** |
| `wave_tokens["W0".."W4"]` / `wave_latency_ms` / `degraded` | **M 线新增** |
| `tool_overhead_ms` / `permission_check_us` / `tool_cache_hit` | **Q 线新增** |
| `schema_build_ms` / `compact_ms` | 埋点计时 |
| `tools_active_count` / `tools_total_count` | registry |
| `compact_trigger` = `auto / reactive / none` | query loop |
| `cost` | `CostTracker`（上游已有 `engine/cost_tracker.py`） |

落 `audit` 或独立 `metrics` 表，导出 JSON 作为**优化前后对比基线**。所有验证用 `ScriptedModel` / fake `api_client`，断言 `cost_zero`，**不产生任何真实 API 费用**（沿用项目既有约束）。

---

## 10. 迁移路径（每阶段可独立回滚）

| 阶段 | 交付 | 验收 | 明确不做 |
| --- | --- | --- | --- |
| **0 基线** | `RunMetrics` + 离线回放脚本 + 越权用例骨架 | 现有 23 条回归 + 25 条意图断言全过；产出基线 JSON；行为零变化 | 不改任何判定与请求构造 |
| **1 Token** | T-1 两级注入 + T-2 缓存 + T-3 压缩账本 + T-4 token 截断 | 固定 prompt tokens 下降 ≥ 60%；`reactive_compact` 次数归零；23 条用例语义不变 | 不碰权限逻辑，不换模型 |
| **2 安全** | S-1~S-4 全套 | S1–S5 越权用例全过；LLM 模式与 rules 模式判定一致；`persona_llm_scope_guard` 用例由挂转过 | 不新增工具，不改 Runner |
| **3 工具速度** | Q-1~Q-7 | `permission_check_us` p99 < 200µs；`tool_overhead_ms` p95 < 2ms；DB 连接复用生效 | 不改工具语义，不加新依赖 |
| **4 文档（D）** | D-1~D-4 + `wb.cmd docs index` | 同一批文档问答用例：`doc_tokens` 下降 ≥ 70%，答案断言不降；增量构建 < 1s | 不做在线爬取、不做 OCR（留到阶段 5） |
| **5 多波（M）** | W0/W1/W3 + `WavePlan` 配置化 | 白名单意图下「总 token 下降 + 通过率不降」；`waves.enabled` 默认 false | 不做 self-refine 循环；不默认全量开启 |
| **6 性能/发行**（可选） | P 线剩余 + 形态 A 正式 vendor + CLI 入口 `sh` | `workbench/` 19 工具零改动；`agent_shell/` 零改动 | 不做多租户 / 登录鉴权 |

**顺序理由**：阶段 1 收益最大且风险最低；阶段 2 补安全洞；阶段 3 是纯提速、无行为变化；**阶段 4（文档）是阶段 5（多波）的前置**——没有按节检索，W1 就没有可省的输入，多波会变成纯加钱。

---

## 11. 兼容边界与风险

**保持不动**：`agent_shell/`（L1 边界）、`harness.py` + `evals/cases.json`（离线评测层）、Workbench 19 个工具的 `BaseTool` 子类与 `input_model`、`wb.cmd` 全部命令、离线优先与零 API 费用约束。

**风险**：

1. 上游 0.1.x 接口仍在快变（见 `docs/openharness-gap-analysis.md` 第 7 节），vendor 必须锁定 fork point，升级时按目录 diff。
2. 两级工具注入会改变模型可见工具集，可能让某些离线回放用例的 `tools` 断言失效——需在阶段 1 同步调整用例，而不是放宽断言。
3. 中文 token 估算的校准系数要在离线回放里用**固定语料**标定，不能拍脑袋填常数。
4. S-1 改判定顺序后，现有 Workbench 的 7 个 `_SAFE_WRITES` 会重新经过命令/路径规则，需回归确认没有误拦截（大概率没有：它们不带 `command`，但 `code_index` 带 path）。
5. 前缀缓存要求 system prompt **逐字节稳定**；任何动态时间戳、随机 ID 混入前缀都会让缓存失效，必须移到末尾 user message。
6. T-1 的激活状态要跨压缩保留，否则长会话里模型会"忘记"自己发现过的工具。
7. **D 线**：分块边界错会导致语义断裂——保留 `parent_heading` 回退，且代码块/表格永不切开；索引与源文件不同步——`mtime + size + 双端 hash` 三重校验。
8. **M 线**：多波是**串行 4 次调用**，延迟会上升——W0/W1 必须能短路（规则命中就不调模型），否则交互式场景体验变差；小模型输出质量不足——用 JSON schema 强约束 + 解析失败即跳过该波。
9. **M 线**：`set_model()` 只影响后续轮次，波次切换必须靠 `QueryContext.resolve_model()` 这处最小改动；**不要**用 monkey patch 绕，否则上游升级即断。
10. **Q 线**：连接池与缓存都引入状态——SQLite 连接在 fork / 文件替换后需重建；工具结果缓存只允许 run 内、只读、可关闭，避免脏读。
11. **Q 线**：跳过 Pydantic 校验的"快速路径"必须严格限定为「同工具 + 同形状 + 上次成功」，否则会把校验漏洞变成安全漏洞。

---

## 12. 需要你拍板的三点

1. **发行版形态**：A 瘦核心 vendor（本文推荐）/ B 全量 git fork / C pip + 补丁层。
2. **工具集范围**：只保留项目自有的 19 个工具（本文推荐，schema 开销直接降一个数量级），还是保留上游 43 个内置工具（需要靠 T-1 的两级注入控制）。
3. **多波的默认姿态**：`waves.enabled=false` + 意图白名单（本文推荐，先证收益再放开），还是一开始就对所有请求开启（省事但无法证明收益，且延迟上升）。

定这三点之后，阶段 0 可以直接开工；或者先只做阶段 0 的基线测量，拿到真实数字再决定优化幅度。
