# Workbench 使用与集成说明

> 版本 0.1.0 · 2026-11-11
> 代码位置：`workbench/`（与 `agent_shell/` 并列，是另一条主干）

## 1. 它是什么

一个跑在本机的 **Agent 任务工作台**：聊天指令驱动任务处理，数据落库，
代码空间可读、可向量化检索，页面负责待办 / 已完成 / 汇总 / 统计 / 导出 /
打印排版，所有工具调用经过权限判定并留审计。

**两条主干互不影响**：

| | `agent_shell/`（原有） | `workbench/`（本次新增） |
| --- | --- | --- |
| 编排 | LangGraph 五节点串行无环 DAG | 意图解析 → 工具调用循环 |
| 能力面 | 仅 `add` / `current_time`，无副作用 | 数据库、代码空间、文件读取、任务写入 |
| 安全 | `safety.py` L1 白名单 | OpenHarness `PermissionChecker` + 路径/SQL 规则 + 审计 |
| 用途 | CLI / REST / MCP / Studio 脚手架 + 离线回归评测 | 实际业务工作台 |

> ⚠️ **安全边界变更**：用户已明确要求开放数据库与代码空间能力，
> 因此 `safety.py` 的 L1「只有两个纯函数」白名单**不适用于 Workbench**。
> Workbench 用自己的权限层治理，见第 7 节。原有 `agent_shell` 的 L1 未改动。

## 2. 快速开始（Windows）

```bat
wb.cmd init                :: 建库
wb.cmd demo                :: 灌 9 条演示任务（时间戳摊在近 14 天）
wb.cmd index               :: 向量化代码空间
wb.cmd serve               :: 启动 http://127.0.0.1:8787
wb.cmd check               :: 集成自检
```

等价的跨平台命令：

```bash
python -m workbench.cli init
python -m workbench.cli demo
python -m workbench.cli index --force
python -m workbench.cli chat "加个任务：修复登录超时 #后端 高优先级"
python -m workbench.cli chat            # 交互式会话
python -m workbench.cli stats
python -m workbench.cli export --format print
python -m workbench.cli serve --port 8787
```

打开页面后：左侧切换视图；顶部聊天框下指令；右上角导出 / 打印。
`/print` 是独立的 A4 打印页，`/docs` 是 FastAPI 自动生成的 API 文档。

## 3. OpenHarness 集成到什么程度（实事求是）

`openharness-ai==0.1.9` 已真实安装并 import 验证通过。**直接复用**的类：

| OpenHarness 组件 | 在 Workbench 中的作用 |
| --- | --- |
| `tools.base.BaseTool` | 19 个工具的统一基类：`name` / `description` / `input_model` / `async execute` |
| `tools.base.ToolResult` / `ToolExecutionContext` | 归一化返回与执行上下文（cwd、metadata） |
| `tools.base.ToolRegistry` | 单一注册表，`to_api_schema()` 自动生成 JSON Schema |
| `permissions.PermissionChecker` / `PermissionSettings` / `PermissionMode` | 执行前判定：工具白名单、拒绝规则、只读放行、Plan 模式禁写 |
| `memory.manager.add_memory_entry` / `memory.search.find_relevant_memories` | 跨会话长期记忆（OpenHarness 的 MEMORY.md 体系） |
| `api.openai_client.OpenAICompatibleClient` + `engine.query_engine.QueryEngine` | **可选** LLM 主循环（`WORKBENCH_LLM=1`） |

**自行实现的部分及原因**：

- **离线意图解析器**（`engine.py`）：`QueryEngine` 强依赖可流式调用的模型 API，
  默认离线跑不了，也违背项目「避免真实 API 费用」的约束。因此默认用规则解析，
  两条路径**共用同一个 ToolRegistry 与 PermissionChecker**；开启 LLM 时
  才走 `QueryEngine.submit_message()`，失败自动降级回规则模式。
- **数据层 / 向量化 / 页面 / 导出**：OpenHarness 不含这些业务子系统
  （也没有 evals / benchmark），工作台自己实现。
- **`runtime.call()`**：在工具执行前后补了 Pydantic 校验、权限判定、审计落库；
  LLM 模式由 QueryEngine 自己走同样的 registry + checker。

> 换句话说：这是「**以 OpenHarness 为工具与权限基座**」的集成，
> 不是把整个 CLI coding agent 换进来。理由与 `docs/openharness-gap-analysis.md`
> 第 5 节一致——两者定位不同，全量替换会丢掉 Studio 可视化与离线评测层。

## 4. 已落地的用户能力

| 需求 | 实现 |
| --- | --- |
| 连数据库 | 内置 SQLite 工作台库开箱即用；`WORKBENCH_EXTERNAL_DB_URL` 可接外部 SQLite / Postgres，只读查询工具 + 页面 SQL 面板 |
| 读代码空间 | `code_read` / `code_grep` / `code_glob` / `code_outline`，路径越界拒绝；支持按项目根写相对路径，也接受 `space` 参数指定空间 |
| 多代码空间 | 空间可注册、可切换、可删除；索引按 `ws_id` 隔离，同名文件互不覆盖 |
| 写代码 | `code_write` / `code_patch` / `code_mkdir` / `code_move` / `code_delete` / `code_run`，写前备份、可回滚、敏感路径拦截、命令白名单 |
| 向量化代码空间 | `code_index` 增量索引，按 60 行 / 10 行重叠分块，本地 hashed TF-IDF + 余弦检索，存 SQLite；`code_search` 语义检索 |
| 读文档空间 | `doc_index` 按标题级增量索引；`doc_toc` 看目录、`doc_section` 按节读取、`doc_search` 检索、`doc_verify` 校验 `path:line` 引用。长文档不再整篇入上下文 |
| 聊天指令处理任务 | 25 类中文指令解析，支持复合指令（`完成 3，汇总：已修复`），可选 LLM 主循环 |
| 待办 / 已完成 / 汇总 | 任务表 + 三个视图 + `task_list` / `task_complete` / `task_summary` |
| 任务派给 Agent 执行 | 「执行台」把任务变成一次运行：只读演练（无需 Key，定位落点 + 生成计划）或实际执行（QueryEngine 改代码），六阶段进度与逐步时间线持久化，可停止、可导出 Markdown |
| 任务链路反查 | 「链路」把任务与改动打通：每次写入带 `run_id/task_id`，可按任务列出修改项、行内看 diff、一键回滚，并列出产出的文档与依据段落 |
| 今日 / 计划 / 人天 | 任务带人天与所属需求，按天排期；今日页勾完成，计划页七列看负载（超 1 人天标红） |
| 需求 | 需求下挂任务，人天与进度往上汇总 |
| 日小记 / 周报 | 小记草稿按当天完成的任务自动生成；周报按需求分组拼成 Markdown，可复制 / 下载 |
| 资源库 | 网页 / 数据库 / 服务器 / 仓库的链接与凭证位置收口，凭证只记环境变量名 |
| 页面 | FastAPI + 单页前端（无 CDN、无外部依赖），14 个视图 |
| 导出 | CSV（带 BOM，Excel 不乱码）/ JSON / Markdown / 可打印 HTML |
| 打印排版 | 独立 `/print` 页：`@page A4`、分组与表格行禁止跨页断裂、KPI 卡片、隐藏交互元素，可直接另存 PDF |
| 统计页面 | 完成率环形图、状态 / 优先级 / 负责人 / 标签条形图、近 14 天完成趋势柱状图（纯 SVG） |
| 操作 | 新建、开始、完成、重开、删除、改状态 / 优先级 / 负责人、标签、描述、完成说明 |

### 37 个注册工具

| 分组 | 工具 | 能力 |
| --- | --- | --- |
| 任务 | `task_create` `task_complete` `task_update` `task_delete` `task_export` | write |
| 任务 | `task_list` `task_summary` `task_stats` | read |
| 计划 | `plan_view` | read |
| 计划 | `plan_move` | write |
| 代码 | `code_index` | write |
| 代码 | `code_search` `code_read` `code_grep` `code_glob` `code_outline` | read |
| 写代码 | `code_write` `code_patch` `code_mkdir` `code_move` `code_delete` | write |
| 写代码 | `code_run` | write |
| 写代码 | `code_writes` | read |
| 写代码 | `code_revert` | write |
| 空间 | `code_spaces` | read |
| 空间 | `code_space_use` `code_space_add` | write |
| 文档 | `doc_index` | write |
| 文档 | `doc_toc` `doc_section` `doc_search` `doc_verify` | read |
| 数据库 | `db_query` `db_tables` | read |
| 记忆 | `memory_remember` | write |
| 记忆 | `memory_recall` | read |
| 元 | `current_time` | read |

### 多代码空间（可选、可增加）

代码空间不再是一个写死的根目录，而是可注册、可切换的集合：

- `workspaces` 表存名称 / 根目录 / 类型 / 备注 / active；默认空间由
  `WORKBENCH_CODE_ROOT` 初始化，之后可在页面或 CLI 里增加。
- `code_files` 主键改成 `(ws_id, path)`，`code_chunks` 加 `ws_id`；两个空间
  可以有同名 `README.md` 而互不覆盖。
- 所有读工具都接受可选 `space` 参数（名称或 ID），不传就用当前空间。
- **全局切换**：侧栏「代码空间 · 全局」常驻在品牌区下方，任何视图（今日 / 计划 /
  文档 / 数据库…）都能切；点名称弹出空间列表（根目录、文件数、片段数、当前标记），
  点谁切谁。切换后当前视图原地重画、编辑器与检索结果清空、URL 上的 `?file=` 去掉，
  其它已打开标签页通过 `localStorage` 收到通知并跟随（代码页会重画）。
  服务端在 `workspaces.is_active` 之外，另把「上次操作的空间」写进
  `kv.last_space_id / last_space_at`；页面、聊天工具、CLI、`/api/*`
  读到的永远是同一个空间。
- **记住上次工作空间**（三层，逐级兜底）：
  1. 浏览器：切换时写 `localStorage.wb_last_space`；进入页面首屏 `restoreLastSpace()`
     比对服务端 active，不同就自动切回本地记录并提示「已回到上次使用的空间」。
     记录指向的空间已被删除时清掉记录、保持当前空间，不报错。
  2. 服务端：`activate_space()` 在同一事务里更新 `is_active` 与 `kv.last_space_id`；
     `active_space()` 以 last 优先，所以 `is_active` 被迁移或手工 SQL 改动后仍能还原。
  3. 启动：`init_db()` 按 `last_space_id` 校正 `is_active`，**重启服务后进入的还是上次那个**。
  记录失效（空间被删）时自动回退到 `is_active` → 第一个空间，不会留下悬空状态。
- 代码页卡片内仍保留同一个切换入口（与侧栏共用一份状态），另有
  `＋ 添加空间` 注册新目录；删除空间只清索引，**不动磁盘文件**。
- 文档空间的根目录默认跟随当前代码空间（`WORKBENCH_DOC_ROOT` 显式设置后固定，
  适合「代码一个空间、文档另一个目录」）。
- CLI：`wb code spaces / add / use / rm / index / writes / run / selftest`；
  `wb code spaces` 会显示「当前空间」和「上次操作」时间。

### 写代码能力

| 工具 | 行为 | 安全约束 |
| --- | --- | --- |
| `code_write` | 整文件写入 | 空间内路径、2 MB 上限、写前备份、保留原文件行尾 |
| `code_patch` | 精确子串替换 | `old` 必须唯一匹配，否则拒绝；`replace_all` 需显式开启 |
| `code_mkdir` / `code_move` | 建目录 / 移动 | 目标已存在则拒绝；目录移动后建议重建索引 |
| `code_delete` | 删除文件或目录 | 文件先备份进回收区；非空目录需 `recursive=true` |
| `code_run` | 编译 / 测试 / 类型检查 | 白名单前缀、无 shell、60s 超时、输出截断 |
| `code_writes` / `code_revert` | 查写记录 / 回滚 | 按写入 ID 恢复备份，或删掉新建的文件 |

拦截规则：`.git` / `.venv` / `node_modules` 等目录，`.env` / `*.pem` / `*.key` /
私钥文件等敏感路径（`.env.example` 模板除外）。每次写操作都进 `code_writes`
与 `audit`，可追溯、可回滚。

## 5. 聊天指令速查

```
加个任务：修复登录超时 #后端 高优先级
新建任务 重构登录模块 负责人 张三 紧急 2026-11-20
待办：写周报 #周报 低优先级
完成 3，汇总：已定位并修复
把 5 改为进行中 / 删除 7
列出待办 / 看看已完成 / 汇总 / 统计
导出 csv / 导出 json / 导出 markdown / 导出打印页 / 打印排版
索引代码空间 / 向量化代码空间
搜代码 权限判定 / 代码里哪里处理权限 / grep PermissionChecker
读文件 workbench/config.py / 有哪些文件
查文档 中文 token 估算 / 搜文档 多波模型 / 文档目录
查数据库 SELECT id, title, updated_at FROM tasks LIMIT 5
有哪些表
记住 客户偏好 A4 打印排版 / 回忆 打印
帮助
```

复合指令用 `；`、`，然后`、`然后再`、`接着` 连接，最多 3 段 / 5 个动作。

## 6. 数据库

任务、需求、资源、计划、小记、人员、会话、审计、文档与代码索引都存在同一个库里，
**存哪由 `WORKBENCH_DB_URL` 决定**：

| 配置 | 存储位置 |
| --- | --- |
| 不设 | `workbench/data/workbench.db`（零配置，离线可跑） |
| `sqlite:///D:/data/workbench.db` | 指定路径的 SQLite |
| `mysql://user:pwd@host:3306/workbench` | MySQL（库不存在会自动建，utf8mb4） |

- 表：`tasks` `requirements` `daily_notes` `resources` `workspaces` `sessions`
  `messages` `audit` `code_files` `code_chunks` `code_writes` `doc_files`
  `doc_chunks` `kv`；人员门户另有 `people` `persona_messages` `analysis_runs`。
  `code_files` 与 `doc_files` 都以 `(ws_id, path)` 为主键，索引按空间隔离。
- **表结构只有一份**：MySQL 的 DDL 由 `db.SCHEMA`（SQLite 语法）在运行时转换
  （`dbio.mysql_ddl`）。`INTEGER PRIMARY KEY AUTOINCREMENT` → `BIGINT AUTO_INCREMENT`，
  参与主键 / 唯一 / 索引的 `TEXT` → `VARCHAR(400)`，其余 `TEXT` → `LONGTEXT` 并去掉默认值。
- **SQL 只有一套**：仓库层照旧写 `?` 占位和 `ON CONFLICT ... DO UPDATE`，
  `dbio.mysql_sql` 翻成 `%s` 与 `ON DUPLICATE KEY UPDATE ... VALUES(col)`，
  并给保留字列名（`kv.key`）加反引号。
- 老库缺列时按 `table_info` 自动补 `req_id` / `est_days` / `act_days` / `plan_date` / `link`；
  老 SQLite 库的 `code_files` 会重建成 `(ws_id, path)` 复合主键，索引归属默认空间。
  MySQL 是新建表，一开始就是复合主键。
- **搬迁**：`wb.cmd db migrate --dry-run` 先数行，再去掉 `--dry-run` 执行；逐表核对
  源 / 目标行数，非空目标必须加 `--replace`。`wb.cmd db info` 看后端与每张表行数。
- **外部只读库**：设置 `WORKBENCH_EXTERNAL_DB_URL`：
  - `sqlite:///D:/path/to/app.db`（以只读 `mode=ro` 打开）
  - `postgresql://user:pwd@host:5432/db`（需 `pip install "psycopg[binary]"`）
- **只读策略**（`db.py: ExternalDB.validate`）：仅允许单条
  `SELECT / WITH / SHOW / DESCRIBE / EXPLAIN`；多语句、写关键字（词边界匹配，
  不误伤 `created_at` / `updated_at`）、`PRAGMA` / `ATTACH` 全部拒绝；结果最多 500 行。
- 未配置外部库时，`db_query` 查询工作台自己的库（MySQL 后端下 `sqlite_master`
  会被改写成 `information_schema`，老写法照样能跑）。

## 7. 权限与安全

| 模式 | 行为 |
| --- | --- |
| `readonly` | OpenHarness `PLAN` 模式：所有写工具拒绝，只读工具放行 |
| `default`（默认） | 18 个常用写工具显式放行并**逐条审计**；其余写操作需确认；危险命令模式拒绝 |
| `auto` | `FULL_AUTO`：全放行（不建议对外网暴露时使用） |

其它硬性约束：

- 代码空间所有路径经 `safe_path()` 校验，必须落在**当前空间根目录**内；
  切换空间后边界随空间变化，跨空间读写会被拒绝。
- 写代码额外约束：`.git` / `.venv` / `node_modules` 等目录与 `.env` / `*.pem` /
  `*.key` / 私钥文件不允写；单文件 2 MB 上限；写前自动备份，`code_revert` 可回滚；
  删除进回收区。
- `code_run` 只接受 `ALLOWED_COMMANDS` 白名单前缀（16 组：compileall / pytest /
  unittest / npm test / npm run build / npx tsc / go test / cargo check 等）；
  mvn 单独按「安全 goal（clean/compile/test/package/verify/install）+ 安全 flag
  + 安全 `-Dkey=value` 属性」校验，支持 `cd <空间内子目录> && mvn ...`。
  拒绝 shell 元字符，`shell=False`、60s 超时（可调至 300s）、输出截断。
  中文 Windows 上通过 `MAVEN_OPTS` 强制 mvn/javac 英文 + UTF-8 输出，避免 GBK
  报错被按 UTF-8 解码成乱码、模型读不懂编译错误。
- 忽略 `.venv` / `.git` / `node_modules` / 隐藏目录等；单文件上限 512 KB；
  扩展名白名单；二进制与大文件跳过。
- 每次工具调用写 `audit` 表：工具名、能力级别、参数、判定结果、说明；
  每次写入另写 `code_writes`，记录备份路径与可回滚标记。
- 服务默认只监听 `127.0.0.1`，不对外暴露。

## 8. 向量化实现与边界

`vectors.py` 默认 provider `local-hash-tfidf`：

1. 分词：英文 / 数字 / 下划线 token + 中文单字与双字 gram + 驼峰拆分；
2. blake2b 哈希到 1024 维，sublinear TF 加权，L2 归一化；
3. 稀疏向量 JSON 存 `code_chunks.vector`，检索算余弦，
   叠加词面精确命中加权和路径命中加权。

**优点**：零依赖、零 API 费用、确定性、完全离线、增量索引只处理 mtime 变化的文件。
**边界**：语义泛化能力弱于模型 embedding，同义 / 跨语言检索效果有限。
需要更强效果时设 `WORKBENCH_EMBEDDING=openai` + `WORKBENCH_LLM=1` +
`OPENAI_API_KEY`，会切到 `text-embedding-3-small`（产生费用），然后
`wb.cmd index --force` 重建。

## 9. 文档空间（D 线）

对应 `docs/super-harness-design.md` §6。核心主张：**文档不该整篇塞进上下文**，而应作为
可寻址资源——先给目录，再按需取节，不确定位置时检索。

### 跟着工作空间走

- 文档根目录**默认就是当前代码空间的根目录**：在侧栏切换空间，文档页同步换根、
  换清单、换检索范围。`WORKBENCH_DOC_ROOT` 显式设置时根目录被固定，不再跟随。
- `doc_files` 主键是 `(ws_id, path)`、`doc_chunks` 带 `ws_id`，每个空间一份索引，
  同名文件互不覆盖；老库启动时按 `doc_index_root` 自动归到对应空间。
- 页面 / API / 工具都接受空间参数：`/api/docs/*?ws=<名称或ID>`、
  `doc_*` 工具的 `space` 参数、`wb.cmd docs index --space py-agent-shell`。

### 支持的格式（`workbench/docextract.py`）

| 格式 | 抽取方式 | 说明 |
| --- | --- | --- |
| `.md` `.markdown` `.mdx` `.txt` `.rst` | 直读文本 | 走 Markdown 标题分块 |
| `.docx` | `zipfile` + `ElementTree` 读 `word/document.xml` | 按 `w:outlineLvl` / `Heading N` / `标题 N` 还原层级，表格转管道表，**零第三方依赖** |
| `.pdf` | `pypdf`（装了才启用） | 每页前加 `## 第 N 页`，便于按页取节；扫描件无文字层会提示 |
| `.html` | 去标签转 Markdown | 默认**不扫描**（代码工程里的 html 多是界面/皮肤），需要时用 `docextract.extract()` 单独抽 |
| `.doc` | 不支持 | 二进制格式，报「请另存为 .docx」，并计入 `unsupported` 列表 |

扫描时跳过 `static / templates / public / assets / uploads` 目录与 Office 的
`~$xxx.docx` 锁文件；索引结果里 `unsupported` 会列出被跳过的文件与原因。

### 分块规则

`docs.py: split_sections()` 按 Markdown 标题层级切，而不是按字符：

- 围栏代码块（``` / ~~~）内的 `#` **不当作标题**，代码块与表格**不切开**；
- YAML front-matter 跳过，不进正文；
- 单块超过 `doc_chunk_tokens`（默认 800）时按空行段落再切，切点不在代码块 / 表格内部；
- 每个 chunk 存 `heading_path`（如 `["3. 优化设计", "T-3 修正压缩账本"]`），
  取节时可按前缀回退到父节补上下文。

### 三个读工具替代整篇读入

| 工具 | 作用 | 典型开销 |
| --- | --- | --- |
| `doc_toc` | 标题树 + 每节 token 数 + 一句话摘要 | 200–1400 token |
| `doc_section` | 按标题取正文（默认含子节），按预算截断 | 300–2000 token |
| `doc_search` | BM25 + 标题加权（命中标题最多 ×1.8），返回该读哪一节 | 500–1200 token |

### 实测收益（2026-11-16，本机 8 篇文档 / 139 节）

| 文档 | 全文 token | 目录 token | 省 |
| --- | --- | --- | --- |
| `docs/super-harness-design.md` | 12756 | 1401 | 89% |
| `docs/openharness-gap-analysis.md` | 6795 | 655 | 90% |
| `README.md` | 5063 | 447 | 91% |
| `docs/workbench.md` | 5709 | 423 | 93% |
| `docs/people-agents.md` | 3140 | 324 | 90% |
| 合计（含其余 3 篇） | 35161 | 3563 | **90%** |

「目录 + 命中一节」的典型组合：`12756 → 1401 + 671 = 2072`，省 **84%**。
（`wb.cmd docs measure <doc> --heading <节>` 可复现单篇数字。）

### 引用校验

`doc_verify` 扫文档里的 `path:line` 引用，检查文件是否存在、行号是否越界。
引用基准按「文档声明 → 文档所在目录 → 文档根 → 代码根 → 包根 → 包根上一级」依次尝试；
引用第三方包内部源码时，在文档 front-matter 里声明基准：

```yaml
---
ref_bases:
  - .venv/Lib/site-packages/openharness
---
```

裸文件名（只写 `query.py` 而不带目录）只在全库唯一命中时才算解析成功，多命中记为
`ambiguous`，不算失败——避免把「同名的 api/query.py 与 engine/query.py」误报成缺失。

### CLI

```
wb.cmd docs index [--force]        建立 / 更新索引（增量）
wb.cmd docs status                 索引统计（文件 / 节 / token / 类型分布）
wb.cmd docs toc <doc>              看目录
wb.cmd docs section <doc> --heading 关键词 [--budget 800]
wb.cmd docs search --query "..." [--k 5]
wb.cmd docs verify [<doc>]         校验 path:line 引用
wb.cmd docs measure <doc> --heading 关键词   量单篇省了多少 token
wb.cmd docs selftest               离线自测（临时库，22 条断言）
```

配置：`WORKBENCH_DOC_ROOT` 默认跟随 `WORKBENCH_CODE_ROOT`；只索引
`.md / .markdown / .mdx / .txt / .rst`，单文件上限 2 MB，忽略 `.venv` / `.git` / 隐藏目录。

### 页面：文档空间

侧栏「空间 → 文档空间」，或直接打开 `http://127.0.0.1:8787/?view=docs`。

一屏四块：上方 KPI（文档数 / 节数 / 全库 token / 文档根）、检索与维护条、
左侧文档清单、右侧「目录 + 正文 + token 对比」。

- 点文档 → 列出完整目录（层级缩进、每节 token、一句话摘要），并默认打开第一个二级节；
- 点目录项 → 右侧取这一节，超过预算标「已按预算截断」，可一键复制粘进对话；
- 检索 → 命中节按 score 排序，「打开这一节」直接跳到对应文档的对应节；
- 增量索引 / 强制重建 / 引用校验 → 与 CLI 同一套实现，`wb.cmd docs <x>` 等价。

token 对比条把「整篇进上下文」和「目录 + 命中节」画成两条，实时跟当前选中节变化。

对应 REST 接口（`web.py`，参数与 CLI 同名）：

```
GET  /api/docs/status            统计 + 文档清单
GET  /api/docs/toc?doc=
GET  /api/docs/section?doc=&heading=&budget=
GET  /api/docs/search?q=&k=&doc=
GET  /api/docs/measure?doc=&heading=
GET  /api/docs/verify?doc=
POST /api/docs/index?force=
```

路径越界（`doc=../../etc/passwd`）统一返回 400，不会读到文档根之外。
页面响应带 `Cache-Control: no-cache`，改模板刷新即生效，不会拿到旧页面。

**边界**：v1 只做 BM25（无向量混合、无 PDF / OCR）。扫描件与图片进不来，
这条留给 `docs/super-harness-design.md` §7.6 的多模态 W1 波次。

## 10. 个人工作流：任务 / 人天 / 需求 / 计划 / 小记

这条线把「任务台账」升级成**以我为中心的一天**：录任务时带人天和所属需求，排到具体某天，
当天做完进小记，周末自动成稿。

### 数据模型

`tasks` 在原表上补 5 列（老库自动 `ALTER TABLE`，不丢数据）：

| 列 | 含义 |
| --- | --- |
| `req_id` | 所属需求，0 = 未归属 |
| `est_days` | 估算人天，0.5 的倍数 |
| `act_days` | 实际人天 |
| `plan_date` | 计划日 `YYYY-MM-DD`，空 = 未排期 |
| `link` | 任务相关链接（需求单 / 设计稿 / 接口文档） |

新增三张表：

| 表 | 用途 | 关键字段 |
| --- | --- | --- |
| `requirements` | 需求的父级，人天在这里汇总 | `code` `kind`（需求/缺陷/技术债/运维）`status` `link` |
| `daily_notes` | 一天一条小记 | `day`（主键）`done` `blocked` `next` `hours` |
| `resources` | 网页 / 数据库 / 服务器 / 仓库 | `kind` `url` `env_var` `note` |

`resources.env_var` **只存环境变量名，不存密码**；连接串也不该带明文口令。

### 四条主线

```
录入（任务 + 人天 + 需求） → 排期（plan_date） → 今日（做 + 勾完成） → 复盘（小记 → 周报）
```

- **人天容量**：按 1 人天 / 天计，计划页某天合计超过 1.0 标红，排爆了一眼能看到。
- **小记草稿**：点「生成草稿」按当天完成的任务自动填 `done`，把 `doing` 填进 `next`，再人工改。
- **周报**：本周完成任务按需求分组 + 每日小记拼成 Markdown，可复制或下载 `.md`。

### 对话里怎么用

```
今天做什么                       → plan_view（单天）
本周计划                         → plan_view（七天负载 + 未排期数）
把 修复登录超时 排到明天           → plan_move（标题关键字定位）
把 #30 挪到周四                   → plan_move（#ID 精确指定）
把 修复登录超时 移出计划          → plan_move（day 传空）
加个任务：补单元测试 2人天 明天     → task_create（自动解析人天与计划日）
```

日期认得：`今天 / 明天 / 后天 / 大后天 / 周四 / 下周三 / 11-20 / 2026-11-20`。
标题关键字命中多个任务时，工具会回候选列表要求用 `#ID` 指定，不会瞎猜一个改。

### 页面

侧栏「工作 → 今日 / 计划 / 需求」，复盘「周报」，空间「资源」。

| 视图 | 地址 | 内容 |
| --- | --- | --- |
| 今日 | `/?view=today` | 今天待投入人天、今日任务勾选、未排期池、日小记编辑 |
| 计划 | `/?view=plan` | 周一到周日七列，任务卡 + 人天负载，超 1.0 标红；下方未排期池 |
| 需求 | `/?view=reqs` | 需求列表、进度条（按人天优先、退回任务数）、展开看其下任务 |
| 周报 | `/?view=weekly` | 本周完成/人天/涉及需求、Markdown 草稿、按需求明细、每日小记 |
| 资源 | `/?view=resources` | 按类型分组的链接卡片，`web/doc/repo` 可点开 |

### REST 接口

```
GET  /api/today?day=            今日任务 + 本周概况 + 小记 + 草稿 + 未排期
GET  /api/plan?start=           某周七列 + 未排期池
POST /api/plan/task             单个任务排期 / 移出（day 传空串）
POST /api/plan/bulk             批量排期
GET  /api/requirements          需求列表（带任务数、人天、进度）
POST/PATCH/DELETE /api/requirements[/{id}]
GET  /api/requirements/{id}/tasks
GET  /api/daily?day=            小记 + 当天草稿
POST /api/daily                 保存小记
GET  /api/weekly?day=           周报（含 draft_md）
GET/POST/PATCH/DELETE /api/resources[/{id}]
```

`/api/tasks` 的 `POST` 与 `PATCH` 同步支持 `req_id` / `est_days` / `act_days` / `plan_date` / `link`。

### 边界（还没做）

- **写代码**：沿用代码空间 + 可配置模型的 QueryEngine，不在这一层重复造。
- **自动抓取**：小记不会自己去读 Git 提交或工单，草稿只依据本库里的任务。
- **对话调计划只覆盖两条动作**：看计划（`plan_view`）与排期（`plan_move`）。
  「这周谁最忙」「按需求重排优先级」这类还需要 LLM 模式规划，规则模式不硬凑。

## 11. 执行台：把任务派给 Agent，进度看得见

前面几节解决「记下来、排好期」，这一节解决「真的动手」。

### 11.1 两个入口

| 入口 | 位置 | 行为 |
| --- | --- | --- |
| 单条任务 | 待办 / 进行中列表每行的 `▶ 执行` | 直接按**自动**模式派发，跳到执行台并选中这次运行 |
| 执行台 | 侧栏「工作 → 执行台」（`/?view=runs`） | 选任务 + 选模式 + 开始；左边历史运行，右边实时时间线 |

顶部下拉里只有未完成的任务；空间跟随左侧全局空间切换器。

### 11.2 两种模式

| 模式 | 是否需要 Key | 做什么 | 会不会改文件 |
| --- | --- | --- | --- |
| `dry` 只读演练 | 不需要 | 检索关键词 → 定位候选文件与命中行 → 生成计划 → 展开代码片段 → 语法基线 | **不改** |
| `live` 实际执行 | 需要可用模型（门户里配的默认模型，或 `.env` 的 `OPENAI_*`） | 离线计划 + 上下文包一起进 prompt，OpenHarness `QueryEngine` 按计划读文件、`code_patch`、跑验证 | 会（每步有备份） |
| `auto` | — | 能 live 就 live，否则自动降级 dry | 视情况 |

没配 Key 时选 `live` 会被禁用，接口返回可读原因，不会静默失败。

**live 的轮次与工具**：轮次上限取 `WORKBENCH_RUN_TURNS`（默认 16；模型台账里的
`max_turns` 只管人员 Agent，不管执行台）。执行期只暴露代码读写/检索/验证和文档
检索工具；索引重建、空间切换、任务、数据库、记忆类工具一律不开放，避免小模型把
轮次花在与管理动作上。prompt 里明确要求「第 1 轮读候选、第 2 轮起 patch、最后留 2 轮
验证收尾」；某条清单轮次用尽时不自动续跑也不静默降级，而是弹审批卡让人工三选一：
「继续执行（追加 `WORKBENCH_CONTINUE_TURNS` 轮，默认 8）」「换个思路继续（同样追加
轮次，但先复盘已落盘内容与失败原因，再以更小步子落盘，不重复失败过的做法）」或
「终结本条，继续下一条」，超时按终结处理。同一次运行内、同一空间、同一条验证命令且
之后没有新写入时，复用上次成功结果（`-B` 不参与比对），省一次编译等待。

**审批分工（人工只决策方案）**：smart 策略下除高风险（删除、签名/算法、敏感
位置、白名单外命令）外的可回滚写入全部自审放行，不再按补丁行数 / 新旧文件卡
审批；高风险仍挂人工审批卡。模型可用 `plan_decision` 工具把方案级取舍（实现
路线、口径冲突、影响面大的选择）挂成**带 2–4 个选项的决策卡**，人工点选一个，
模型按所选方案继续；超时无人决策时按推荐方案（第一个选项）继续并在总结注明。
技术细节（命令写法、补丁打法、编译失败重试）由模型内部消化，不询问人工。

### 11.3 进度是怎么算的

六个阶段，进度单调推进，页面按 1 秒轮询增量拉取（`?after=<seq>`）：

```
接收任务 4 → 检索上下文 22 → 生成计划 40 → 执行改动 46…86 → 验证 88 → 汇总 96…100
```

- 状态：`queued / running / done / failed / cancelled`
- 每条步骤落 `run_steps`（`kind` = `phase|think|tool|ok|err|warn|file|plan|note|done`），
  带 `ok`、`ms`、`tool`，页面按 kind 上色、可折叠明细。
- 进度**持久化在库里**，不是内存态：刷新页面、换标签页、第二天再看都还在。
- 运行中可点「停止」：置 `cancel_req=1`，执行器在每个步骤前检查并退出；
  已写入的文件保留，可在「代码空间」页按写记录回滚。

### 11.4 数据表

```sql
task_runs(id, task_id, ws_id, title, status, phase, mode, model, progress,
          plan, summary, error, cancel_req, tool_calls, write_count,
          created_at, started_at, finished_at)
run_steps(id, run_id, seq, kind, phase, title, detail, tool, ok, ms, ts)
```

`plan` 存 JSON 数组（执行计划），`summary` 存 Markdown 汇总，可直接导成工单评论。

### 11.5 REST / CLI

```
POST /api/tasks/{id}/run        {mode: auto|dry|live, space}
GET  /api/runs?task_id=&limit=&active=
GET  /api/runs/{id}?after=<seq> 统一返回 {run, steps}；after>0 只回增量
POST /api/runs/{id}/cancel
GET  /api/runs/{id}/log         整条时间线导出 Markdown
```

```bash
wb.cmd run start 3 --follow            # 派发并跟随打印每一步
wb.cmd run start 3 --mode dry          # 只读演练
wb.cmd run list                        # 历史运行
wb.cmd run show 12                     # 单次运行的完整 JSON
wb.cmd run cancel 12
wb.cmd run selftest                    # 39 条断言，临时库 + 临时空间
```

### 11.6 边界与安全

- **dry 不写文件**：自测里对每个文件做内容哈希比对，`code_writes` 必须为 0。
- **live 的空间亲和**：工具默认作用于「当前活动空间」，所以运行期间会临时切到
  该 run 的空间，结束后切回；同时只允许一个 live 运行（拿不到锁直接报错）。
- **口令脱敏**：代码片段里 `password= / token: / secret=` 这类值在落库前替换为 `***`，
  时间线和导出的 Markdown 都不会带明文。
- **定位质量**：关键词来自任务标题/描述/标签，英文标识符优先，中文按标点与虚词切段；
  命中后按「代码 > 脚本 > 文档」加权，`node_modules` / `.pnpm-store` / 构建产物直接降权。
- **已知限制**：
  - 空间没建索引时退化为受控扫盘（只收代码类扩展名），定位不如索引准；
  - 任务和代码不在同一空间时，dry 只能提示「切空间」，无法跨空间搜；
  - live 目前没有「改前 diff 确认」环节，靠写前备份 + `code_revert` 兜底。

### 11.7 桌面端

不用自己开浏览器：项目根双击 `wb-desktop.cmd`，会打开一个没有地址栏和标签页的
原生 WebView 窗口，里面就是完整工作台。

```bash
wb-desktop.cmd                 # 复用 8787 上已有的服务，没有就自己起一个
wb-desktop.cmd --port 8899     # 换端口
wb-desktop.cmd --attach-only   # 只连已有服务，没人监听就报错
wb.cmd desktop                 # 等价命令（venv 已装 pywebview 时）
```

实现在 `workbench/desktop.py`：启动 uvicorn 线程 → 等端口就绪 → `webview.create_window()`。
依赖 `pywebview>=6.2`（Windows 上使用系统 Edge WebView2），已写进 `requirements.txt`。
关掉窗口时，如果服务是这个窗口自己起的，会一起停；如果连的是已有 `wb.cmd serve`，
不会动它。

#### 独立 exe（不需要 Python）

```bash
build-exe.cmd                  # 生成 dist/Workbench.exe（单文件，约 58 MB）
dist\Workbench.exe             # 双击打开原生窗口
dist\Workbench.exe --port 8899 # 换端口
dist\Workbench.exe --attach-only
```

打包由 `Workbench.spec` + `workbench_exe.py` 完成，PyInstaller 6.22 已加进
`requirements.txt`。exe 里的静态页面、后端模块、pywebview / uvicorn / openharness
依赖都已内嵌；目标机只需 Windows 10/11 + 系统 Edge WebView2 运行时。

可写数据**不落在 exe 的临时解压目录**，而在 exe 同级：

- `data/`：workbench.db、index.db、backups/、exports/
- `workspace/`：默认代码空间（可在 `.env` 用 `WORKBENCH_CODE_ROOT` 改）
- `materials/business.example.md`：人员材料样例
- `.env.example` → 复制为 `.env` 即可改数据库、端口、代码根目录
- `workbench.log`：无控制台模式下的输出和异常；启动失败还会弹原生错误框

无窗口自检（不弹 GUI，只验证冻结包能加载模块并起服务）：

```bash
set WORKBENCH_EXE_DIAG=1
set WORKBENCH_EXE_DIAG_PORT=8899
dist\Workbench.exe
type dist\workbench.log
```

打包时未把项目根目录的 `.env` 写进 exe，避免把 API Key / 数据库口令带到别的机器。

## 12. 链路：任务 → 修改项 → 产出文档

执行台回答「现在跑到哪了」，链路回答**「这条任务到底改了什么」**。两者是同一份
运行记录的两个视角：链路不重新推理，只把已经发生的改动按任务归拢。

### 12.1 数据从哪来

| 表 | 存什么 | 谁写 |
| --- | --- | --- |
| `code_writes` | **修改项的唯一真相**：`run_id` / `task_id` 在写入时直接打上，另存一份改后内容 `snapshot` | `codewrite._record()`，所有落盘路径共用 |
| `run_artifacts` | 不落盘的过程记录：`ref_code` / `ref_doc`（凭什么改这里）、`verify`（验证结果）、`doc_out`（产出文档标记） | `runner._record_refs()` / `_add_artifacts()` |

为什么不用「时间窗 + 空间」猜：早期 live 是用 `_max_write_id` 取运行前后差集，
并发或人工在页面上改文件时会串。现在 run_id 由 `contextvars` 带到工具线程
（`codewrite.bind_run()`），`asyncio.to_thread` 会复制上下文，工具层签名不用改。

`actor='run:N'` 的写入在 `_migrate` 里统一回填 `run_id/task_id`，历史改动也能反查。

### 12.2 snapshot：回看「当时」而不是「现在」

只存备份（改前）时，同一个文件改两次，第一次的 diff 会拿「改前」和「当前」比，
把第二次改动也算进去。所以写入时额外存一份改后内容（≤512KB，文本），
`diff()` 优先用快照，`after_source=snapshot`；没有快照的老记录回退到当前文件，
并在 `note` 里注明「其后还有 N 次改动」。

### 12.3 REST / CLI

```
GET /api/tasks/{id}/trace     任务 → 运行 / 修改项 / 产出文档 / 依据 / 验证
GET /api/traced-tasks         有链路的任务（跑过或有过归属改动）
GET /api/changes?task_id=&run_id=&q=&limit=
GET /api/changes/{write_id}/diff   单条修改项的 unified diff
```

```bash
wb.cmd trace task 3                    # 一条任务的完整链路
wb.cmd trace tasks                     # 哪些任务可追溯
wb.cmd trace list --q workbench/runner.py --limit 20   # 反查：谁改过这个文件
wb.cmd trace diff 41                   # 看某次写入改了什么
wb.cmd trace selftest                  # 32 条断言，临时库，不碰线上
```

### 12.4 页面

侧栏「链路」（`/?view=trace&task=3`）：左侧是有链路的任务，右侧依次是
统计条 → 修改项表（「看改了什么」行内展开 diff，红色减 / 绿色增）→ 运行 →
产出文档 → 依据 → 验证。任务列表里点标题也直接进这条任务的链路。
顶部可按文件路径反查，命中项点任务号跳回完整链路。

回滚按钮直接调 `POST /api/code/revert`：回滚后文件恢复，但**链路记录不删**，
只多一条 `op=revert` 的账本行——审计需要「改过又撤回」这个事实。

### 12.5 边界

- chat 里直接写的文件 `actor='chat'`、`run_id=0`，不进任务链路（没有任务归属）；
- dry 运行只有依据与验证，修改项为空，页面会明确提示「跑实际执行才有」；
- 移动/删除记录没有文本 diff，只给动作与目标路径。

## 13. 配置项

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WORKBENCH_DB_URL` | 空 | 存储后端；空 = 本地 SQLite，`mysql://user:pwd@host:3306/workbench` = MySQL |
| `WORKBENCH_DB` | `workbench/data/workbench.db` | SQLite 库路径（`WORKBENCH_DB_URL` 为空时生效） |
| `WORKBENCH_CODE_ROOT` | 项目上一级（`D:/agent`） | **默认空间的初始根目录**；启动后可在页面 / CLI 增加更多空间 |
| `WORKBENCH_DOC_ROOT` | 空 | 留空 = 文档根目录跟随**当前代码空间**；填了则固定该目录，不随空间切换 |
| `WORKBENCH_EXTERNAL_DB_URL` | 空 | 外部只读数据库 |
| `WORKBENCH_PERMISSION_MODE` | `default` | `readonly` / `default` / `auto` |
| `WORKBENCH_LLM` | `0` | `1` = 通用聊天默认走 QueryEngine（需可用模型）。执行台与人员 Agent 不走这个开关 |
| `WORKBENCH_EMBEDDING` | `local` | `local` / `openai`（后者需同时开 LLM） |
| `WORKBENCH_RUN_TURNS` | `16` | 实际执行时单条清单的最大工具调用轮数 |
| `WORKBENCH_CONTINUE_TURNS` | `8` | 轮次用尽经人工批准后，本条追加的轮数；`0` = 只提供「终结」 |
| `WORKBENCH_APPROVE_TIMEOUT` | `600` | 审批等待秒数，超时按「拒绝 / 终结」处理；页面显示倒计时 |
| `WORKBENCH_TREE` | `1` | 工作树日志总开关；`0` = 不落 tree.md、不提炼习惯、不注入 |
| `WORKBENCH_TREE_DIR` | `data/tree` | 工作树目录（冻结版默认 exe 同级 `data/tree`） |
| `WORKBENCH_HABITS_INJECT` | `1` | `0` = 只记录与提炼，不把习惯注入提示词（页面开关也被锁死） |
| `WORKBENCH_HABITS_CRON` | `30` | 习惯定期提炼间隔（分钟，运行收尾会即时触发，这是兜底）；`0` = 关闭 |
| `WORKBENCH_HOST` / `WORKBENCH_PORT` | `127.0.0.1` / `8787` | Web 监听地址 |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` | — | 模型的**兜底**配置；门户里配的模型优先 |

## 14. 验证记录（2026-11-11）- `wb.cmd check`：OpenHarness 5 个集成点全部 `OK`；19 个工具注册成功。
- 意图解析回归：**25 / 25 通过**。
- 聊天指令端到端：12 条指令 **0 失败**，覆盖任务 CRUD、汇总、统计、导出、
  代码检索 / 读取、数据库查询、长期记忆。
- Web 端点：**17 / 17 返回 200**（页面、任务、统计、汇总、代码、数据库、
  审计、工具 schema、CSV 导出、打印页、Swagger、聊天、建任务、SQL 查询）。
- 安全：`readonly` 模式下 `task_create` / `code_index` 被拒，只读工具放行；
  多语句 / INSERT / PRAGMA / 路径越界全部拒绝。
- 代码空间：31 文件 / 161 片段，索引耗时秒级，provider `local-hash-tfidf`。
- 兼容性：安装 `openharness-ai` 后，原有 `agent_shell` **23 条离线回归用例
  仍为 21 PASS / 0 FAIL / 2 SKIP，退出码 0**；`compileall` 通过。
  （它会把 `websockets` 从 17.4 降到 15.0.1，HTTP/REST 路径不受影响；
  若后续用 MCP over WebSocket，需单独回归。）

### 2026-11-16 增补（文档空间）

- `wb.cmd docs selftest`：**22 / 22 通过**（临时库 + 临时文档目录，全程离线）。
  覆盖围栏代码块里的 `#` 不算标题、目录层级、取节不串节、子节开关、预算截断、
  超长节分块、BM25 标题加权、引用校验、增量索引、路径越界拒绝。
- 真实文档库：8 篇 / 132 节 / 33156 token；目录化后 3390 token（省 90%）。
- `wb.cmd docs verify`：46 条 `path:line` 引用**全部解析成功**，0 缺失 / 0 越界 / 0 歧义。
- 工具注册表：19 → **24** 个（新增 `doc_toc` / `doc_section` / `doc_search` /
  `doc_index` / `doc_verify`），`doc_index` 纳入 `default` 模式白名单并逐条审计。

### 2026-11-16 增补（代码空间与写代码）

- 数据库迁移：`code_files` 重建为 `(ws_id, path)` 复合主键、`code_chunks` 加
  `ws_id`；38 文件 / 211 片段自动归属默认空间，**无丢失**。
- 新增空间 `py-agent-shell`（`D:/agent/py-agent-shell`）：47 文件 / 322 片段，
  索引、检索、切换、删除全部通过；与默认空间 `D:/agent` 并存。
- `wb code selftest`：**23 / 23 通过**（空间注册与切换、同名文件隔离、路径越界、
  写 / 补丁 / 回滚、删除进回收站并恢复、敏感文件拦截、命令白名单、最后一个空间不可删）。
- `wb check`：5 个集成点 OK，**37 个工具**注册成功；`compileall` 通过。
- 页面实测：空间下拉切换、添加空间、`?file=` 直接打开文件（442 行）、写记录 4 条
  带「回滚」按钮，布局无重叠。
- 回归：`docs selftest` 仍 **22 / 22**；文档索引 8 篇未受影响。

### 2026-11-16 修复（空间切换「点了没反应」）

- 现象：代码空间那一栏用的是原生 `<select onchange="useSpace(...)">`，
  在内嵌预览里点开、选中另一项后，**服务端收不到任何 activate 请求**
  （日志里只有手工 curl 的那几条），看起来就是「切不了工作空间」。
- 定位：后端没问题 —— `POST /api/spaces/{id}/activate` 单测与 curl 均 200，
  切换后 `/api/code/status` 立刻反映新的 active 空间。问题出在原生 select
  的弹层/事件在 iframe 预览里不可靠。
- 修法：换成自定义菜单。按钮常显当前空间名，点开是空间列表（名称、根目录、
  文件 / 片段数、「当前」标记），点哪一项就切哪一项；点空白或 Esc 关闭。
  切换后清空编辑器与检索结果、去掉 URL 上的 `?file=`，并用 toast 报出新空间
  与规模，避免「切了但界面没变」的错觉。
- 验证：同源探针页模拟「点按钮 → 菜单展开 → 点另一项」，结果菜单收起、
  按钮文案变为 `py-agent-shell`、KPI 变成 45 文件、toast 文案正确，
  服务端日志出现 `POST /api/spaces/3/activate 200`。
- 回归：`wb check` 5 个集成点 OK、37 工具；`wb code selftest` 23 / 23。

### 2026-11-16 清理（去演示数据 + 两处卡顿）

- **清空演示 / 测试数据**：`tasks` 10、`requirements` 1、`resources` 1、
  `daily_notes` 1、`people` 5、`analysis_runs` 1、`sessions` 6、`messages` 70、
  `audit` 61 全部清空；`workbench/exports/` 的测试导出件与
  `workbench/data/backups/` 的自测备份一并删除。
  **保留**真实索引：`workspaces` 3 个空间、`code_files` 83、`code_chunks` 538、
  `doc_files` 8、`doc_chunks` 140、`kv` 里的索引时间戳。
  清理前整库备份在 `.workbuddy/backups/workbench-<ts>.db`。
- **人员档案不再自动长回来**：`roles.list_people()` 默认改为
  `refresh_if_empty=False`；示例材料由 `materials/business.md` 改名为
  `materials/business.example.md`；Web 启动只在 `business.md` 真的存在时才
  自动分析一次。否则一打开 `/people` 就被示例材料灌回 5 个演示人员。
- **索引接口阻塞事件循环**（真 bug）：`/api/code/index` 这类同步重活直接跑在
  `async` 端点里，扫描大仓库时整个服务所有请求一起超时。现在
  `code/index`、`code/search`、`code/grep`、`code/files`、`code/read`、
  `code/outline`、`docs/index`、`people/analyze`、`materials` 全部走
  `asyncio.to_thread`。
- **`/api/people` 要 15 秒**（真 bug）：`codebase.outline()` 每次都用
  `glob_files` 扫盘（`D:/project/lims-all` 这种 2 万文件的仓库要 12 秒），
  而 `materials.collect()` 会调它。改成读 `code_files` 表的已索引清单，
  `outline` **12.4s → 0.009s**，`/api/people` 15s → 21ms。
  另加 `codebase.indexed_files()`，页面文件筛选也改走数据库。
- `/api/health` 的 `code_root` 改为报告**当前活动空间**的根目录，
  不再固定显示 `settings.code_root`。
- 回归：`wb check` 5 集成点 OK / 37 工具；`code selftest` 23 / 23；
  `docs selftest` 22 / 22；空库下今日 / 计划 / 需求 / 周报 / 资源 / 文档 /
  数据库 / 审计 / 人员页全部 200。

### 2026-11-16 增补（MySQL 存储后端）

- 新增 `workbench/dbio.py`：SQLite / MySQL 双后端。占位符 `?` → `%s`、
  `INSERT OR IGNORE` → `INSERT IGNORE`、`ON CONFLICT … DO UPDATE` →
  `ON DUPLICATE KEY UPDATE … VALUES(col)`、保留字列名加反引号、
  `sqlite_master` / `PRAGMA table_info` 在 MySQL 上改写成 `information_schema`。
- 新增 `workbench/dbmigrate.py` 与 `wb db info|tables|source|migrate`：
  建表 + 整库复制 + 逐表行数核对，默认拒绝写非空目标。
- `db.py` 的 `connection()` / `transaction()` 改成转发到 `dbio`，仓库层、
  工具层、页面层**一行未改**；`roles.py` 的建表走同一套方言转换。
- 修掉两处 SQLite 专属写法：`people ORDER BY rowid`（MySQL 无 rowid，改按 `id`）、
  `/api/people` 的逐表 `PRAGMA` + `COUNT(*)`（17 张表 34 次往返，改成
  `table_info_many` / `count_rows_many` 各一次，722ms → 246ms）。
- 自测隔离：`spaces_selftest` / `docs_selftest` 强制 `settings.db_url=""` 并
  `dbio.reset()`，永远跑临时 SQLite，不会往线上库写脏数据。
- 迁移实测（`<主机>:<端口>/workbench`，MySQL 5.7.44）：
  17 张表建好，**779 行**搬运完成，逐表 `source == target`，`mismatched` 为空：
  `code_files` 83、`code_chunks` 538、`doc_files` 8、`doc_chunks` 140、
  `workspaces` 3、`kv` 7；任务 / 需求 / 资源 / 人员等业务表本来就是 0 行。
- 空库回归：`/api/health` 199ms、`/api/stats` 125ms、`/api/today` 197ms、
  `/api/spaces` 79ms、`/api/docs/status` 58ms、`/api/people` 350ms；
  页面 `?view=today` 正常渲染，无 JS 报错。
- 写入闭环：聊天「加个任务 … 2人天 明天」→ MySQL 里出现 `tasks#1` 且
  `plan_date=2026-11-17`，验证后删除；代码空间「新建空间 → 写文件 → 改文件 →
  白名单命令 → 写记录 → 回滚 → 删除 → 删空间」全通，测试数据已清。
- 回归：`wb check` 5 集成点 OK / 37 工具；`code selftest` 23 / 23；
  `docs selftest` 22 / 22。

### 2026-11-16 空间切换改为全局（侧栏常驻）

- 侧栏品牌区下方新增「代码空间 · 全局」切换器（`.side-ws`），**任何视图**都能切；
  代码页卡片里的入口保留，两者共用 `S.spaces / S.activeWs` 一份状态。
- 切换动作改为「激活 → 同步空间列表 → 重画当前视图」；侧栏名称、悬浮提示
  （名称 / 根目录 / 文件 / 片段）、代码页 KPI 一起更新；`?file=` 自动清掉。
- 多标签页通过 `localStorage['wb_ws_sync']` 通知，其它页跟随后刷新侧栏，
  代码页额外重画；服务端仍只有一条 `is_active`，不存在「每个页面各一份」。
- 验证（同源探针页，测完已删）：在 `?view=today` 里点侧栏 → 菜单 `display:block`
  → 点「默认空间」→ 服务端 `POST /api/spaces/1/activate` 生效，侧栏变
  「默认空间」、页脚根目录变 `D:\agent`、今日页重画、提示条报
  「已全局切换到「默认空间」…」→ 再点回 `py-agent-shell`，`/api/spaces`
  确认 active 已还原。
- 回归：`wb check` 5 集成点 / 37 工具，`code selftest` 23 / 23，
  `docs selftest` 22 / 22；`?view=today` 与 `?view=code` 均无 JS 报错。

### 2026-11-16 文档空间跟随工作空间 + 多格式（18:0x）

- 文档根目录从「固定 `WORKBENCH_DOC_ROOT`」改为「默认跟随当前代码空间」，
  `doc_files`/`doc_chunks` 加 `ws_id`（主键 `(ws_id, path)`），每个空间独立索引；
  老库启动时按 `doc_index_root` 自动归属，MySQL 用 `DROP PRIMARY KEY + ADD PRIMARY KEY`
  迁移，已有 8 篇 / 140 节无损归到默认空间。
- 新增 `workbench/docextract.py`：md/txt/rst 直读、docx 用 zip+XML 还原标题与表格
  （不引 python-docx）、pdf 走可选 `pypdf`、html 去标签（默认不扫描）。
  扫描跳过 `static/templates/public/assets/uploads` 与 `~$` 锁文件。
- 检索从「每次拉全空间正文算 BM25」改成「SQL `LIKE` 预筛候选块 → 本地 BM25」：
  远端 MySQL 全量拉 4 MB 正文要 13 s，预筛后 0.1–3 s（`云枢` 112 ms）。
- 修「文档只有一级标题时，目录占位 `(文档开头)` 取节报错」。
- 实测（`lims-all` = `D:/project/lims-all`）：340 篇（docx 31 / pdf 20 / text 289）、
  9338 节、179 万 token，首次全量 40 s，增量 6.4 s（341 篇全部跳过）；
  6 个 `.doc` 与 3 个坏 docx 进 `unsupported`。`py-agent-shell` 空间 7 篇 / 151 节。
- 回归：`docs selftest` 34 / 34（含 docx 标题/表格、按空间隔离、检索不串），
  `code selftest` 23 / 23，`wb check` 5 集成点 / 37 工具。

### 2026-11-16 执行台：任务 → Agent → 实时进度（18:2x）

- 新增 `workbench/runner.py` + `task_runs` / `run_steps` 两张表。任务从「一行记录」
  变成「一次可跟踪的运行」：六阶段进度、逐步时间线、可停止、可导出。
- `dry` 只读演练无需 Key，也能给出**真实**落点：关键词切分 → 代码定位（索引优先，
  无索引时受控扫盘）→ 命中行片段（口令自动脱敏）→ 按文件类型生成计划 →
  Python 文件的 `ast` 语法基线。全程不写文件、不跑命令。
- `live` 走 OpenHarness `QueryEngine`：上下文包（候选文件 + 命中行 + 相关文档）
  直接进 prompt，工具调用事件逐条落 `run_steps`，结束后按 `code_writes` 增量
  统计改动文件并做语法检查；同一时刻只允许一个 live 运行。
- 前端新增「执行台」视图（`?view=runs`）：派发表单 + 运行列表 + 进度条 + 阶段条
  + 时间线（按 kind 上色、可折叠明细）+ 汇总 Markdown 渲染；任务行加 `▶ 执行`。
  1 秒轮询 `?after=<seq>` 只取增量，刷新/切走再回来看得到同一条时间线。
- 接口：`POST /api/tasks/{id}/run`、`GET /api/runs`、`GET /api/runs/{id}?after=`、
  `POST /api/runs/{id}/cancel`、`GET /api/runs/{id}/log`。
  CLI：`wb run start|list|show|cancel|selftest`（`--follow` 跟随打印）。
- 实测（`lims-all`，任务 #1）：演练 16 步 / 6.9 s 完成，命中 2 个可改代码文件
  （`lims/msg_log_dept_check.py`、`MigrationSyncStatus.java`）+ 10 篇相关文档，
  计划 7 步；页面进度条、阶段条、时间线全部正常，无 JS 报错。
- 回归：`run selftest` 25 / 25（关键词、缓存目录过滤、不写文件、口令脱敏、
  增量拉取、参数校验、live 未配置原因），`code selftest` 23 / 23，
  `wb check` 5 集成点 / 37 工具 / executor 状态。
- 链路（2026-11-16）：`trace selftest` 32 / 32（写入带 run_id/task_id、
  跨任务不串、文档产出识别、三种 diff 形态、历史快照不受后续改动干扰、
  老写入按 actor 兜底、回滚不抹账本）。线上 MySQL 实测：一次运行写两文件 +
  改一处，链路返回 3 个修改项 / 1 篇产出文档，`diff` 的 `after_source=snapshot`。

### 2026-11-17 live 连续 12 轮空转的修复

- 现象：任务 #4 连续 5 次 `MaxTurnsExceeded (12)`，23 次工具调用几乎全是
  `code_grep` / `code_glob` / `code_spaces` / `doc_index`，一次 `code_patch` 都没有。
- 根因：离线生成的计划只写进 `task_runs.plan` 和时间线，**从未进入发给模型的
  prompt**，提示词却说「按上面的计划」；上下文包只列候选文件，没有强制先读；
  执行期又暴露了 35 个工具，小模型把轮次花在重建索引与宽泛检索上。
- 修复：`_live_prompt()` 把计划、优先落点和轮次纪律显式注入；执行期改用
  `LIVE_TOOLS` 白名单；`MaxTurnsExceeded` 追加可读的时间线说明。
- 回归：`run selftest` 39 / 39（新增计划注入、落点注入、轮次纪律、工具白名单、
  审批预览可读性、审批步骤号/倒计时/完整明细、离线智能分析断言）。审批步骤现在会把
  `code_patch` 的 `old/new` 原文展开，不再只给一段被截断的转义 JSON。
- 审批按钮（2026-11-17 15:0x）：早期只在详情顶部的 `runApproveBar` 渲染，用户滚到
  时间线里那条「等待审批」时看不到按钮，两次各等 5 分钟超时自动拒绝。现在
  **批准/拒绝按钮同时内嵌到时间线的那条审批步骤里**，首次出现时自动滚动到它；
  顶部栏也保留。接口带 `seq` 与 `expires_in`，点按钮时回传 `seq` 防止误批旧步骤；
  默认等待从 300 秒提到 600 秒，并显示倒计时。
- 审批弹窗（2026-11-17 15:4x）：新审批会从**页面底部滑出弹窗**，展示工具、原因、
  文件路径、改前/改后原文，下面给「批准 / 拒绝」单选和「确定 / 取消」按钮。
  取消只是收起弹窗，不提交决策，时间线里的按钮仍可点；同一步骤不会反复弹。
  点时间线按钮上的「详情」可再次打开。
  按要求未用真实模型重跑 live，避免产生 API 费用。

### 2026-11-26 执行台任务过滤 / mvn 失败根治 / 审批选项化

- 执行记录按任务过滤：执行台「执行记录」头部新增任务下拉（全部任务 / 单任务），
  表单里选任务、任务页「去执行 / ▶ 执行」跳转都会联动过滤，只展示该任务的运行；
  后端 `/api/runs?task_id=` 原本已支持，此前前端未传参。`?run=N` 直达不受过滤限制。
- mvn 老失败的三个根因（run 68 实测）：① lims 仓库根目录**没有聚合 pom.xml**，
  提示词却教模型 `cd lims && mvn -pl <模块> -am`，连报 7 次 not in reactor——
  规划 / 执行提示词与 `code_run` 描述改为「先确认根目录有无聚合 pom，没有就 cd
  进模块目录编译」；② javac 中文报错按 GBK 输出、UTF-8 解码成乱码，模型读不懂
  错误只能盲试——导入 codewrite 即注入 `MAVEN_OPTS=-Duser.language=en
  -Duser.country=US -Dfile.encoding=UTF-8`（实测 mvn -version 显示 en_US / UTF-8）；
  ③ 白名单缺 `install` goal 与安全 `-D` 属性，公共模块改完装不进本地仓库、
  `-Dmaven.multiModuleProjectDirectory=.` 被拒——均已放行（-D 值只认字母数字 ._/-）。
- 审批选项化：smart 策略收窄为「高风险 + 方案决策才人工」，可回滚补丁 / 整文件
  写入不再卡 60 行 / 新文件限制；新增 `plan_decision` 工具与 kind=decision 决策卡
  （2–4 个选项，推荐项置顶，超时按推荐继续），审批通道支持 `option` 参数，
  前端弹窗 / 顶部条 / 时间线按钮按选项渲染；普通审批与轮次用尽卡保持原样。
- 验证：compileall 通过；runner_selftest 147/147、llm_selftest 22/22；
  新增行为临时自测 22/22（mvn 白名单、smart 放行、决策选项流 / 非法选项 / 超时）；
  临时端口 8799 HTTP 冒烟 + 浏览器实测任务过滤、决策卡渲染与提交 payload、
  高风险 / 轮次卡回归，无 JS 报错。未跑真实 live，避免 API 费用。

## 15. 已知限制 / 下一步

1. 规则解析器是关键词驱动，复杂自然语言不如 LLM；开 `WORKBENCH_LLM=1` 可换
   OpenHarness 主循环（会产生费用）。
2. 本地向量是词面 + 哈希，不是语义模型；需要语义检索时切 OpenAI embedding。
3. 没有用户登录与多租户，服务只监听本机；对外发布前需补鉴权。
4. 长期记忆落在 `~/.openharness/data/memory/`，由 OpenHarness 管理，
   与工作台数据库是两套存储。
5. 打印页目前是「任务汇总」一种版式；如需按客户 / 按项目定制模板，
   扩展 `exports.PRINT_TEMPLATE` 即可。
6. Workbench 暂无完整离线回归用例集（原有 `evals/` 只覆盖 `agent_shell`）。
   文档空间已有 `wb.cmd docs selftest`（22 条断言），代码空间有
   `wb.cmd code selftest`（23 条断言）；下一步把 25 条意图解析断言
   固化成 `evals/workbench_cases.json`。（2026-12-24 注：已过时——runner 168 /
   portal 71 / docs 34 / trace 34 / tree 48 等自测套件已建齐并纳入例行验证）
7. **写代码不是全自动 PR**：没有 diff 预览、没有 AST 级重构，`code_patch` 依赖
   原文精确匹配；大范围改动仍建议整文件写。（2026-12-24 注：diff 预览已在
   §33 落地；AST 级重构仍无）
8. **`code_run` 只跑白名单命令**，不执行任意脚本。需要 `git` / 打包工具时扩展
   `codewrite.ALLOWED_COMMANDS`，但不要把 shell 放进来。
9. **目录移动后索引只更新首尾路径**：`code_move` 对目录只重建入口文件，
   移动大目录后请跑一次 `wb code index`。（2026-12-24 已修复，见 §42）
10. **全库引用校验较慢**：`doc_verify` 要把该空间所有正文拉下来做 `path:line` 匹配，
    340 篇 / 9338 节约 40–50 秒（其中 13 秒是远端 MySQL 传 4 MB 正文）。
    只校验单篇时请传 `doc`。（2026-12-24 实测已消解：doc_chunks 迁入本地
    SQLite 后全库校验 4.8s，不再需要特意传 `doc`）
11. **空间可以有父子重叠**（例如 `D:/agent` 与 `D:/agent/py-agent-shell`）：
    技术上允许，但同一文件会在两个空间各存一份索引；建议按项目根划分空间。

## 16. 执行台体验与记忆（2026-11-26/27）

这一轮解决四个问题：页面卡顿、执行台不能专注看、清单沉在页面最底下、没有记忆落地。

### 16.1 页面卡顿：根因与修复

**服务端根因**：所有接口都是 `async def`，里面却直接调同步的远程 MySQL（单次往返
9–200ms）——一个慢请求会占住事件循环，所有页面的请求一起排队。修复：

- `web.py` 新增 `_io()`：处理器里的查库 / 读写全部丢进 6 线程的 `_IO_POOL`；
  长任务（重建索引、跑命令、探测模型）走默认线程池，不占这 6 条线程。
- 轮询合并：`GET /api/runs/{id}` 一次带回 运行头 + 增量步骤 + 最新思考 + 待审批
  （原来每秒两个请求）；`lite=1` 时运行头不带计划、清单只留每条的状态/轮次/落点
  （清单全文 10KB+ 不再每秒重传，指纹 `ck_ver` 变了前端才去拉 `/head`）。
- `runner.list_runs` 只取列表要用的列（原来每行带整份清单 JSON，页面一次拉 40 条
  接近 1MB）。
- `engine.handle` 的建表 / 读写消息全部线程化；建表按连接代次只跑一次。
  实测：慢请求（doc_verify 6s）进行时 `/api/health` 保持 120–150ms，不再被拖住。

**前端根因**：一次长任务几百步、每步正文最长 6000 字全部塞进 DOM；每秒整块重写
统计 / 阶段 / 协作条；任何一次非断网失败让轮询悄悄停掉（看起来就像卡死）。修复：

- 步骤正文懒渲染：点开哪条才渲染哪条（`S.runStepMap`）；
- 统计 / 阶段 / 协作 / 清单按内容签名更新，没变不碰 DOM；
- 轮询失败退避重试（1.1s→15s），连续 5 次才停并在卡片上明说「进度刷新已暂停 · 重试」；
- 审批条按「是不是同一条」重绘，倒计时只改文字。

### 16.2 专注模式与方案窗体

- **专注模式**：运行头部「⛶ 专注」或列表头部「▶ 运行中」——收起侧栏 / 顶栏 /
  聊天条 / 派发表单 / 运行列表，只看当前这次运行；`Esc` 退出。桌面端（pywebview）
  经 `js_api.toggle_fullscreen` 连原生窗口一起全屏。
- **方案窗体**：运行头部「方案」按钮，或协作流程里的「任务清单 / 用例清单」节点
  （带悬停提示）——独立弹窗展示 规划 N 条 + 清单逐条（状态 / 轮次 / 落点 / 验收口径），
  执行中随轮询实时刷新。
- **清单树**：清单是主干，紧跟协作流程条。每条可展开「做了什么」（改动文件 +
  验收口径）和这条的步骤；执行中的一条自动展开、别的自动收起（手动点开过的组
  不再被自动收起）。独立的时间线没有了，准备 / 清单外执行 / 验证汇总作为树上的组。

### 16.3 记忆：工作树（tree.md）+ 习惯

每次询问落一份 `tree.md`（默认 `data/tree/`，`WORKBENCH_TREE_DIR` 可改）：

```
tree/
├── INDEX.md                       最近条目索引
├── habits.md / habits.json        离线提炼的习惯
├── habits.manual.md               手写补充（原样进提示词，最多 8 行）
├── runs/<日期>/run-<编号>-<启动时间>/tree.md   执行台：一次运行一棵树
└── chat/<日期>/tree.md            聊天框：当天指令按时间追加
```

- 树的结构：请求（任务原文 + 附加指令）→ 规划 → 清单逐条（状态 / 轮次 / 落点 / 步骤）
  → 改动与产出 → 验证与汇总 → 错误 / 汇总。纯查库拼装，零 API 费用。
- 运行收尾自动落树；历史运行由启动时的 `backfill` 补齐（也可 `wb.cmd tree backfill`）。
- 页面新增「记忆」视图：条数、最近工作树（点开即读，可下载 .md）、`habits.md` 全文、
  手写补充编辑框、注入开关。运行头部「tree.md」按钮可直接看这次运行的树。
- **习惯**（`habits.py`）：纯 SQL 统计——模式偏好、先演练后执行比例、任务类型、
  清单规模与轮次、审批批准率与被拒最多的工具、附加指令里的纠偏用语、常改目录、
  活跃时段、聊天常用意图。样本门槛（运行 ≥5、清单 ≥8、审批 ≥5 等）不够的不进提示词。
- **注入**：执行台上下文包（`_context_pack`）、聊天模型 system prompt、人员 Agent
  prompt 各带一个「用户习惯」小节（注明「只是倾向，与当前指令冲突时以当前指令为准」）。
  页面开关存 kv；`WORKBENCH_HABITS_INJECT=0` / `WORKBENCH_TREE=0` 是硬闸。
  运行收尾即时提炼一次；`WORKBENCH_HABITS_CRON`（默认 30 分钟）兜底定时提炼。
- 规则页的 **global 层规则现在也注入执行 agent** 的 system prompt（原来只管人员 Agent）。
- CLI：`wb.cmd tree list|show|backfill|habits|selftest`。

### 16.4 验证记录（2026-11-27）

- `wb.cmd tree selftest`：**48/48**（临时库跑演练 → 自动落树 → 结构断言 → 越界拒绝
  → 补历史幂等 → 聊天树脱敏 → 样本门槛 → 手写区 / 注入开关 → 整体关闭）。
- 存量自测：runner **157/157**（新增轮询口 / 精简轮询 / 清单指纹断言）、trace 34/34、
  docs 34/34、spaces 40/40、llm 22/22。
- 接口冒烟：OpenAPI 全部 GET 逐个请求，43 个命中 0 个 5xx；漏 `await` 会在
  这里暴露（AST 静态检查另有 112 个 async 处理器、0 处事件循环上的直接查库）。
- 真实数据：56 棵历史运行树 + 习惯文件由启动 backfill 自动产出。

## 17. 群讨论升级：无限聊 · 自主落任务 · 群里执行（2026-12-16）

群讨论从「有限轮次 → 收口 → 人工生成任务块」升级为可持续推进的工作群。
入口不变：侧栏「群讨论」。

### 17.1 无限聊

- 建群表单默认勾选 **∞ 无限聊**：忽略轮次上限（`max_rounds=0`），
  `{{done}}` / 轮次上限不再自动关群，只有人工点「结束」或「重新总结」才收口。
- 老群可在房间头部点「∞ 无限聊 · 开 / 开启无限聊」随时切换；
  关掉时自动补一个大于当前轮次的上限，不会下一轮立刻收口。
- 每轮照常走完整链路：成员发言 → 主持人圈人续聊 → 组内追问 → 个人边界总结 →
  主持人总结；发消息仍然自动推进一轮，运行中可继续插话纠偏。

### 17.2 自主判断要不要建任务

- 无限聊下，主持人的每轮总结提示都带一段判断指令：只有出现**明确、可开工、
  本轮确认过**的行动项时才输出
  `{{tasks:{"reason":"...","tasks":[{"title":...},...]}}}`；没有就什么都不输出。
- 系统解析标记后：群未关联任务时自动建一条任务承接讨论结论；已关联时把新项
  作为子任务挂到那条任务下（未完成项按新方案替换，已完成项保留）。
- 任务意图按内容指纹去重：同一批任务反复出现不会每轮刷屏；内容有实质变化才
  再贴一张任务卡。任务卡直接在群里显示任务、子任务和「群里执行」按钮。

### 17.3 群里直接执行 + 回帖总结过程

- 任务卡上点「▶ 群里执行」：调用与执行台相同的 `runner.start`，
  但进度与结果回帖成群消息，不用跳页面。只允许执行群里出现过的任务。
- 后台线程跟踪运行：运行中每 2 秒刷新状态 / 阶段 / 进度；
  结束后把 **简要过程 + 交付摘要 + 已完成清单 + 关键节点** 压成一条
  `kind=run` 消息（同一条消息原位更新），可展开看关键节点，
  也可点「打开执行台」看完整时间线。

### 17.4 数据与接口

- `discussions` 新增 `unlimited` 列；新增 `discussion_runs`
  （群 / 任务 / 运行 / 消息 / 总结消息）表；老库自动补列建表。
- 新增消息类型 `task`（自主落任务卡）、`run`（执行进度与总结）。
- 新增接口：
  - `PATCH /api/discussions/{gid}` 支持 `unlimited`；
  - `POST /api/discussions/{gid}/tasks/{task_id}/run` 群里发起执行；
  - `GET /api/discussions/{gid}/runs` 群内执行记录。
- 兼容：有限轮次群、收口总结 `{{subtasks:...}}` 拆任务、调解卡、
  人工打回 / 细化 / 重审逻辑保持不变；仍由各人员 Agent 自己的模型与权限决定发言。

## 18. 主题切换 + 分层记忆（移植 DSH 插件思路）

工作台不加载 JS/TS 插件（DSH 插件跑在独立 pnpm profile 里）。这里把两套插件的**思路**用 Python/CSS 原生实现，不依赖 DSH、不额外消耗模型 token。

### 18.1 主题切换（借鉴 dsh-claude-style）

- 顶栏「◐ 主题」按钮：7 套配色预设（默认蓝 / Claude 暖橙 / DeepSeek 蓝 / 羊皮纸 / 森林 / 暮色 / 蔷薇）
  × 3 档明暗（跟随系统 / 浅色 / 深色）。选择存 `localStorage`（`wb_theme` / `wb_theme_mode`）。
- 实现只在 `:root` 上覆盖 CSS 变量，布局零改动；`prefers-color-scheme` 驱动 auto 跟随系统。
- 深色下对 `.mdbox` / `.memview` 等写死浅底的内嵌区域补了变量覆盖，保证文字可读。

### 18.2 分层记忆（借鉴 dsh-prime-memory）

- 新模块 `workbench/memory_layers.py`：L0 原始流水（tree + 已完成任务结论）→
  L1 原子经验卡 → L2 按 skill / 标题聚类的场景卡 → L3 高频能力 + 长期关注 + 手写偏好的工作画像。
- **相关召回**：给当前指令 / 任务标题做中文 2-gram + 英文分词，与三层记忆打重合度分，
  只把最相关的注入提示词（不是无差别塞最新 N 条）。中文虚词已过滤。
- 注入点：`engine._habit_block(message)` 与 `runner._habit_text(任务标题+描述)` 都把当前上下文
  传给 `memory.prompt_block(query)`；`query` 为空时行为与旧版完全一致（兼容）。
- 记忆页顶部新增「分层记忆」卡片：L0-L3 计数、三列展示、相关召回预览框、「重新蒸馏」。
- 新增接口：`GET /api/memory/layers`（可选 `?refresh=1`）、`POST /api/memory/recall`（返回 `{hits:[...]}`）。
- 仍是纯离线统计，`runner._redact` 脱敏，任何异常降级为空，不影响主流程。

## 19. 飞书云文档：把工作台内容写进飞书

与「IM 互通」里的飞书**群机器人**（收消息 / 发文本）是两条独立通道。这里走**飞书开放平台自建应用**，
把工作台的内容写成**真正的飞书在线文档**（可在飞书里打开、编辑、分享），用于正式归档。

### 19.1 获取凭证（一次性）
1. `open.feishu.cn` → 开发者后台 → 创建**企业自建应用**。
2. 「凭证与基础信息」复制 **App ID** / **App Secret**。
3. 「权限管理」开通 `drive:drive`（云空间读写）与 `docx:document`（创建编辑文档）。
4. 发布应用（或加白名单成员），确保应用对你的云空间有写权限。
5. 可选：在飞书云空间建文件夹，把它的 token 填进 `folder_token`，文档写进该目录；留空写应用根目录。

### 19.2 使用
侧栏「IM 互通」→ 最上方「飞书云文档」卡：填 App ID / App Secret → 保存 → 测试连接 →
选内容类型（周报汇总 / 任务清单需求 / 工作树执行记录 / 文档空间）→ 预览内容 → 写入飞书。
写入成功后返回飞书文档链接，卡片底部保留最近写入记录。

### 19.3 实现要点
- 新模块 `workbench/feishu_docs.py`：tenant_access_token（缓存到过期前 5 分钟）→
  `medias/upload_all` 上传 Markdown 素材（parent_type=ccm_import_open）→ `import_tasks` 创建导入任务 →
  轮询 `import_tasks/{ticket}` 拿文档 URL。全程只 HTTPS。
- 内容全部取工作台现成函数：`repo.weekly()['draft_md']`、`exports.export_tasks('markdown')`、
  `tree.run_tree/list_entries`、`docs.toc/section/list_docs`，不重新造数据。
- 凭证存本地 `app_settings`，接口只回掩码、不进日志；HTTP 层可注入（测试零网络）。
- 四类内容单测 + 全链路 mock（token→上传→导入→轮询）+ token 缓存 + 错误降级均已覆盖。
- 新增接口：`GET /api/feishu-doc/status`、`POST /api/feishu-doc/config`、`POST /api/feishu-doc/test`、
  `GET /api/feishu-doc/content?kind=...`、`POST /api/feishu-doc/push`。

## 20. 能力中心扩容：技能配方 / 用户习惯 / 组内规则 / 文档检索 / 工作树（2026-12-16）

能力注册表由 3 项扩到 8 项，统一由 `workbench/capabilities.py` 的 `REGISTRY` 与 `context_block()` 管理：

| id | 名称 | 场景 | 默认 | 类型 | 产出 |
|---|---|---|---|---|---|
| `memory` | 分层记忆 | chat/group/run | 开 | 注入 | L0-L3 相关记忆 |
| `rag` | RAG 检索增强 | chat/group/run | 关 | 注入 | 代码片段检索 |
| `doc_rag` | 文档检索增强 | chat/group/run | 关 | 注入 | 文档段落检索（`docs.search`） |
| `skills` | 技能配方 | run | 开 | 注入 | 按任务类型匹配执行配方 |
| `habits` | 用户习惯 | chat/group/run | 开 | 注入 | 离线统计的习惯小节 |
| `rules` | 组内规则 | chat/group/run | 开 | 注入 | 全员规则；群聊由 persona 注入三层规则 |
| `worktree` | 工作树记录 | chat/run | 开 | 记录 | 写 `tree.md`，不注入提示词 |
| `theme` | 主题切换 | ui | 开 | 界面 | 纯前端换肤 |

- **技能配方（skills）**：执行上下文包拼装前用 `skills.strip_recipes()` 剥离描述里的旧配方块，再由 provider 匹配注入，关闭后不再出现、开启时不重复；`skills.attach()` 在能力关闭时不附着。
- **用户习惯（habits）**：provider 调 `habits.prompt_block()`，兼容 `habits.inject` / `WORKBENCH_HABITS_INJECT`；engine / persona / runner 三处直接调用已移除，统一走 `context_block()`。
- **组内规则（rules）**：新增 `rules.global_block()` 供 chat/run 注入；group 场景仍由 `persona.system_prompt` 按人员三层继承注入，但受 `capabilities.enabled("rules")` 门控，避免重复。
- **文档检索（doc_rag）**：默认关闭；`docs.search(query, k=3)`，按 `(scene, query)` 3 秒节流，异常降级为空。
- **工作树记录（worktree）**：`kind=record`，无 provider；`tree.enabled()` 接入能力开关，`WORKBENCH_TREE=0` 仍是硬闸。
- 前端能力卡片按 `kind` 显示「记录落盘 / 界面外观」标签；预览默认 query 改为「修复参数修改日志 md5 快照 判定问题」便于命中技能配方。
- 验证：隔离 SQLite 冒烟（默认值、三场景注入、各能力开关、legacy key 同步、persona 规则门控、上下文包无重复）全通过；线上重启后 `/api/cap-center` 返回 8 项，preview：chat=执行经验+用户习惯+组内规则，group=执行经验+用户习惯，run=再加组内规则+skill-recipe。

## 21. 飞书云文档自动写入与写入修复（2026-12-16）

- **修复写入失败**：飞书 `drive/v1/import_tasks` 强制要求 `point` 字段，原代码传了非法的顶层 `folder_token` 导致 `field validation failed`。改为 `point: {mount_type: 1, mount_key: folder_token or ""}`；轮询 `job_status` 修正为 `0=成功 / 1=初始化 / 2=处理中 / 其他=失败`；错误信息带出 `field_violations` 明细。
- **自动写入**（`workbench/feishu_docs.py`）：
  - 设置项：`feishu.doc.auto`（默认开）、`feishu.doc.auto_kinds`（默认 `weekly,tasks,tree`）、`feishu.doc.auto_interval_min`（默认 30 分钟）。
  - 巡检线程 `wb-feishu-auto-cron` 每 60 秒检查一次，到期后对勾选类型各同步一次；内容去重键会剔除标题/正文里的分钟戳与 ISO 生成时间，内容不变返回 `unchanged`，同类短时间重复写有节流。
  - 事件触发：任务执行完成（`run_done`）自动写该次运行的工作树；任务完成（`task_done`，完成接口与状态改 done）自动写任务清单；均走后台线程，不阻塞主流程。
  - 失败只记 `auto_state.last_error` 并在界面提示，不抛异常。
  - 推送历史持久化到 `app_settings`，重启不丢；记录含 `auto` / `trigger`。
- **接口**：`POST /api/feishu-doc/auto`（开关/类型/间隔）、`POST /api/feishu-doc/auto/run`（立即同步一次）。
- **界面**：飞书卡片顶部新增「自动写入飞书」区（开关、内容类型多选、巡检间隔、保存/立即同步、最近巡检与错误提示）；手动写入折叠为「手动写入（按需）」；历史记录显示「自动」标记。

### 21.1 写入到个人云盘文件夹（2026-12-16）
- 原因：未配置 `folder_token` 时文档落在应用自己的云空间根目录，只能凭链接访问，个人云盘（如「公司征途」）里看不到。
- 新增：`parse_folder_token()` 支持粘贴文件夹链接 / `folder_token=` 参数 / 裸 token；`check_folder()` 校验应用是否有权访问并返回文件夹名；`migrate_history_to_folder()` 用 `files/{token}/move` 把历史文档移入目标文件夹。
- 接口：`POST /api/feishu-doc/folder/check`、`POST /api/feishu-doc/folder/migrate`。
- 前端：目标文件夹输入框支持粘贴链接；新增「检查文件夹」「迁移历史文档到该文件夹」按钮与授权指引；修复保存凭证时留空覆盖已有 App ID / Secret 的问题。
- 授权要求：需在飞书云盘把目标文件夹共享给自建应用（可编辑），应用才能在该目录创建/移动文档。

## 22. IM 配置持久化与聊天回复规则（2026-12-16）

- 配置文件：IM 凭证（飞书/企微/微信 + 个人微信 iLink）与回复规则统一持久化到 `workbench/data/im_config.json`（可用 `WORKBENCH_IM_CONFIG` 覆盖），权限 600；首次自动从旧 `app_settings` 迁移，之后以文件为准。新增 `workbench/imstore.py` 负责读写/归一化/缓存。
- 飞书回复：`imgateway` 新增开放平台回复通道，用 App ID/App Secret 换 `tenant_access_token`，调用 `im/v1/messages/{message_id}/reply` 回复原消息（失败回退 webhook）；支持 `url_verification` challenge 与 Encrypt Key AES-256-CBC 解密、Verification Token 校验。需在飞书应用开通 `im:message` 并发布。
- 个人微信（iLink）：扫码绑定凭证也落到配置文件；收到消息按规则处理并 `sendmessage` 回复。
- 回复规则（按平台独立，`/api/im/{platform}/reply`）：`enabled` 总开关、`mode`=`all`/`whitelist`/`off`、`default_reply` 兜底回复；`persons` 个人规则：`id`（飞书 open_id / 微信 user id）+ `mode`=`agent`（交给 Agent）/`custom`（固定回复）/`ignore`（不回）。前端 IM 卡片新增规则编辑区，并展示最近来消息用户便于复制 id。

## 21. 能力 ↔ DSH 插件对应关系（可列出、可更换，2026-12-16）

能力中心每项能力都登记了对应的 DSH 插件，新增 `workbench/dsh_bindings.py`：

- 默认对应：分层记忆→`dsh-prime-memory`、RAG→`@kai232/dsh-rag`、文档检索→`@puwenhui/dsh-rag-kb`、
  技能配方→`dsh-skill-manage`、用户习惯→`dsh-experience-memory`、组内规则→`dsh-workspace-rules`、
  工作树→`@suifei/dsh-ai-team`、上下文用量洞察→`bowenliang123/dsh-context`（能力中心第 9 项，对应执行台的用量明细面板）、主题切换→`dsh-claude-style`；每项另带若干候选项（含说明）。
- 自动探测本机 `~/.dsh/profiles/*/package.json`（可用 `WORKBENCH_DSH_HOME` 覆盖），标注已装/未装、
  版本与 profile；未安装给出 `dsh plugin --profile web add <pkg>` 安装命令（可一键复制）。
- 换绑持久化在 `kv` 的 `capability.<id>.dsh_plugin`（空值 = 恢复默认），校验插件名格式。
- 接口：`GET /api/cap-center/dsh`、`POST /api/cap-center/{cap_id}/dsh {plugin}`；
  `GET /api/cap-center` 每项能力自带 `dsh` 字段（当前插件 / 安装状态 / 候选 / 已装列表）。
- 说明：工作台能力仍为 Python/CSS 原生实现，不直接执行 DSH 插件；绑定只作对应登记与安装指引。

## 22. IM 联络员（回复人）分配（2026-12-16）

每个 IM 通道（飞书 / 企业微信 / 微信公众号 / 个人微信）可在「聊天回复设置 → 联络员 / 回复人」里
从工作台人员中指定一位作为回复人，持久化在 `im_config.json` 的 `reply.<platform>.liaison`：

- 指定后该通道收到的消息由这位人员的 Agent 回复（`persona.agent_for(id).handle`，沿用 TA 的人设、
  权限与模型，会话记为 `im:<platform>:...`）；不指定则走默认 `engine.handle`。
- 联络员被删除时自动退回默认 Agent，不静默；Agent 无回复/出错仍走「兜底回复」。
- 个人例外（按发送人用户 ID 的固定回复 / 不回复）优先级高于联络员。
- 接口：`POST /api/im/{platform}/reply` 增加 `liaison {id, name}`；
  最近消息记录带 `responder`（`liaison:姓名` / `default` / `custom` / `ignored`），页面直接显示由谁回复。

## 23. 系统通知（2026-12-16）

新增 `workbench/notify.py`：应用内通知中心 + 本机系统原生通知。

- 事件源：任务变更 / 验收进展 / 讨论进展 / 执行完成（`dispatch._deliver` / `_deliver_channels`
  统一写一条通知），以及等待审批（`runner._await_approval` 挂审批卡 / 方案决策 / 轮次用尽时）。
- 存储：`workbench/data/notifications.json`（`WORKBENCH_NOTIFY_FILE` 可覆盖），保留最近 100 条，
  同文件存设置：`enabled` 总开关、`events` 五类事件开关、`native` 原生通知、`browser` 浏览器通知、`sound` 提示音。
- 原生通知：macOS `osascript display notification` / Windows PowerShell Toast / Linux `notify-send`，
  argv 传参不拼 shell；失败只记结果不影响业务。
- 接口：`GET /api/notifications?after=&limit=`、`POST /api/notifications/read {ids, mark_all}`、
  `POST /api/notifications/settings`、`POST /api/notifications/test`、`POST /api/notifications/clear`。
- 前端：顶栏 🔔 铃铛 + 未读角标 + 下拉通知中心（点条目标已读 / 全部已读 / 清空 / 测试通知 / 设置），
  每 8s 增量轮询；新通知在前台响提示音 + 右下角浮层，后台按设置弹浏览器 Notification（native 开启时前台不重复）。

## 24. 任务全生命周期闭环：讨论产活 → 执行 → 验收 + 微信/飞书统一分发（2026-12-16）

按「群讨论产生任务 → 进行任务 → 验收任务；群讨论分发到微信和飞书；微信和飞书也能下活」
的思路，把原来断成三截的链路接成一个闭环。

### 架构：三层

```
L3 流程主干   群讨论(无限聊) → 主持人自主落任务 {{tasks}} → 群里执行(runner)
              → 执行完成自动提交验收(doing→review) → 验收通过/打回 → done/回讨论
L2 统一分发   workbench/dispatch.py：事件(task/review/discussion/run) × 通道(wechat/feishu)
              矩阵配置在 im_config.json 的 dispatch 节；各通道独立失败互不影响
L1 IM 双向    微信(iLink)/飞书消息 → engine.handle → 新指令集直接下活；
              出站由统一分发器推送（微信回复原会话，飞书回复最近会话/webhook）
```

### 统一分发器（新模块 `workbench/dispatch.py`）

- 事件四类：`task` 任务变更 / `review` 验收进展 / `discussion` 讨论进展 / `run` 执行完成。
- 通道两个：`wechat`（个人微信 iLink，沿用 ilink.notify 定位手机会话）、
  `feishu`（imgateway.push_text：优先回复飞书最近收到的消息定位会话 → open_id 直发 → webhook）。
- 矩阵开关 + `auto_review` 存 `im_config.json` 的 `dispatch` 节；老配置自动从
  `ilink.dispatch_task/discussion` 迁移微信通道初值。
- `run_finished` 按 run_id 去重（群内 watcher 与 runner worker 双触发只投递一次）；
  来自 `ilink:` / `feishu:` 会话的任务指令不再回推对应通道（回复已直达）。

### 验收闭环

- 执行完成（群里执行 / 执行台后台执行）→ `dispatch.submit_auto_review`：
  任务 `todo/doing → review`（待验收），验收说明写入 review_note。
- 群里：run 总结卡出现「✓ 验收通过 / ✗ 打回」按钮；验收结论自动回帖到
  关联群（新消息类型 `review`，打回带「↩ 打回重对齐」入口）。
- IM：微信 / 飞书收到验收通知，回复「验收通过 N」或「打回 N：意见」即可完成验收。
- 网页：`/api/tasks/{id}/accept|reject` 已有，现在同样回帖群里 + 分发双通道。

### IM 下活指令（微信 / 飞书通用）

| 指令 | 动作 |
| --- | --- |
| `开群：话题 成员：张三、李四` | 建群讨论（成员可省略，自动选默认；默认无限聊） |
| `群 话题：内容` / `群#12 话题：内容` | 给群发话题 |
| `推进群` / `推进群 #12 重点：...` | 后台推一轮，总结完成后推送回 IM |
| `执行 23` / `跑一下任务 标题` | 后台发起任务执行 |
| `提交验收 23 说明：...` | doing → 待验收 |
| `验收通过 23` | 待验收 → 完成 |
| `打回 23 意见：...` | 待验收 → 进行中（意见写进 review_note） |

实现：`tools.py` 新增 5 个工具（group_create / group_topic / group_step / task_run /
task_review，均入 `_SAFE_WRITES`），`engine.py` 离线规则路径新增对应意图；
推进群在独立线程跑 `asyncio.run(run_round)`（IM 事件循环随回复结束关闭，不能挂 task）。

### 配置与接口

- `GET /api/dispatch`：矩阵 + 通道就绪状态 + 飞书推送目标。
- `POST /api/dispatch`：改单元开关（event+channel+enabled）或 auto_review；
  微信通道开关同步回写老字段 `ilink.dispatch_task/discussion` 保持兼容。
- IM 互通页新增「统一分发」卡：4×2 矩阵勾选 + 自动验收开关 + 通道就绪徽标。

### 验证记录

- 离线 mock 双通道：矩阵开/关、review 事件双通道、run 去重、ilink 来源跳微信、讨论轮分发——全过。
- 全链路（临时库）：run 完成 → 自动 doing→review → run 消息带验收状态 → accept 回帖+分发 →
  reject 回帖+分发 → 无群任务优雅跳过回帖 → 讨论轮双通道推送——全过。
- 12 条 IM 指令意图解析全命中；真实服务重启后 `/api/dispatch`、5 个新工具、IM 页 200。

## 25. 主题「更换」真生效：DSH 皮肤插件样式直接接入工作台（2026-12-16）

之前能力中心主题卡的「更换」只登记对应关系，界面毫无变化（用户反馈「主题更换没任何用」）。
现在主题能力绑定的皮肤插件已在本机安装时，皮肤样式会真正接入工作台。

### 实现

- `dsh_bindings.py` 新增皮肤加载：`_plugin_dir` 定位 `~/.dsh/profiles/*/node_modules/<插件>`；
  从插件 `lib/client.js` 提取内嵌 CSS（`const css$N = "..."` 块），按 `skin.json` 的
  `bodyAttr` 识别；选择器改写 `body[data-dsh-xxx]` → `:root[data-theme="dshskin"]`、
  暗色 `[data-ds-dark-theme]` → `[data-dark="1"]`。
- 从亮 / 暗两个规则块提取调色板（`color` / `background-color` / `--maid-reading-surface` /
  `--dsw-alias-label-*` / `--dsw-alias-state-*` / `--maid-shadow`），生成工作台变量桥接
  （--bg/--panel/--ink/--muted/--line/--brand/--ok/--warn/--danger/--shadow 亮暗两套）；
  浅色模式粉彩状态色按亮度自动压暗保证可读；`--brand-hover` 按明暗自动加深 / 提亮。
- 触补块覆盖工作台硬编码色：主按钮 hover、导航文字、侧栏计数徽章、输入框底色、
  表格分隔线、滚动条等。
- 接口：`GET /api/cap-center/{cap}/skin.css`（无皮肤 204）、`GET /api/cap-center/{cap}/skin-meta`。
- 前端：`thLoadSkin()` 拉取皮肤 CSS 注入 `<style id="dshSkinStyle">`，主题菜单动态出现
  皮肤项（如「深海女仆工坊」）；`data-dark` 属性随明暗模式 / 系统主题实时同步；
  能力卡「更换」主题插件后立即刷新皮肤；默认绑定（原生配色）不注入。

### 验证

- 无头 Chrome 截图对比：默认蓝 → 女仆工坊亮色（藏青蕾丝底 + 鎏金按钮）与暗色
  （深海夜蓝 + 鎏金）整体换装生效，徽章 / 输入框 / 滚动条全部融入皮肤。
- `data-dsh-maid-atelier` 选择器 0 残留；恢复默认绑定后皮肤自动消失。

### 多皮肤支持（同日补充）

「别的插件」分三类，加载器现在能自动区分：

- **DSH 皮肤插件**（有 `skin.json` + `bodyAttr`）：可接入。CSS 嵌入两种格式都支持——
  `const css$N = "..."` 字符串（女仆工坊）与反引号模板串（claude-style）。
- **自带完整调色板的**（根块有 color/background-color）：直接提取映射（女仆工坊）。
  提取必须在选择器改写之前做（改写后 body[...] 已不存在——之前的「提取成功」
  实际是默认值碰巧等于女仆配色，已修正为真提取）。
- **只有 accent 的**（如 claude-style，配色继承 DSH 基础主题）：走 accent 驱动的
  中性降级——亮色暖米白/暗色深炭底 + skin.json accent 作 brand（如 #d97757 橙）。
- **主题管理器类**（theme-center / theme-tuner / @solvashq/dsh-theme）：非单一皮肤，
  无法提取，`skin-meta.why` 会说明原因，前端自动回退默认。

默认绑定（dsh-claude-style）现在也能激活皮肤——门槛从「显式换绑才注入」改为
「绑定的插件具备皮肤能力就注入」（CSS 仅在选中 dshskin 主题时生效，不影响原生配色）。
`skin_meta` 新增 `why` 字段：未绑定 / 插件未安装 / 非皮肤插件 / 无可提取样式。

## 26. 飞书长连接收消息：不用公网回调也能双向互通（2026-12-16）

飞书开放平台「事件与回调」选择「使用长连接接收事件」时，飞书不再向工作台 HTTP 回调地址推事件。
新增 `workbench/feishu_ws.py`，用 `lark-oapi` 官方 WebSocket 客户端主动连飞书网关接收事件：

- **启动 / 重启**：服务启动时 `feishu_ws.boot()` 按 `im_config.json` 的 `feishu.enabled + app_id + app_secret`
  自动建连；`POST /api/im/{platform}/config` 保存飞书配置后 `sync(force=True)` 热重启
  （停旧连接 → 新凭证重连）；手动重连接口 `POST /api/im/feishu/ws/restart`。
- **事件 → 消息链路**：订阅 `im.message.receive_v1`，lark 回调线程只把事件转成与 HTTP 回调同构的
  payload 入队（立即 ACK，不阻塞心跳），独立线程 `wb-feishu-msg` 用 `asyncio.run(imgateway.handle(
  "feishu", payload, verify_sign=False))` 走原有「回复规则 → 联络员/默认 Agent → 回复原消息」链路；
  `sender_type=app` 的自身消息忽略；消息幂等沿用 `imgateway._seen`；收到消息即 `remember_feishu_push`，
  统一分发可回推最近会话。群里 `@机器人` 的 `@_user_n` 占位符在 `_feishu_text` 里清掉。
- **状态 / 界面**：`/api/im/status` 附带 `_feishu_ws`（running/connected/last_error/last_msg_error/
  events/processed/last_event_at/reconnects）；IM 飞书卡片新增「🔗 长连接收消息」状态条与「重连」按钮。
- **依赖 / 打包**：`requirements.txt` 增加 `lark-oapi>=1.4.0`；PyInstaller spec 的 hiddenimports 收集 `lark_oapi`。
- **验证**：离线链路测试通过（事件解析 → 入队 → fake Agent → 回发 open_id → 记录推送目标）；
  真实服务启动后长连接已连通（`connected: true`，应用 `cli_ab***5c1e`），重连接口热重启后 3 秒内重新连上，
  日志无残留异常；`/api/dispatch` 通道就绪 `{"wechat": true, "feishu": true}`。

## 27. 皮肤插件完整插画还原：从「只有配色」到「宫殿 + 立绘 + 蕾丝」（2026-12-16）

「深海女仆」皮肤之前只有藏青紫配色，没有预览图里的宫殿背景、鲸鱼娘立绘与蕾丝花边——
因为插件不只用 CSS：`lib/client.js` 里还有 **JS 运行时**做了三件事：

1. `setProperty("--maid-*-art", url(${ASSET_CONST}))` 把 18 个插画 URL 注入 body；
2. `createElement("img")` + `dataset.maidCharacter` 动态创建左右立绘；
3. `data-skin-chrome` 装饰层（top-trim/bottom-trim/sidebar-corners）与 `data-skin-trim-layer` 也是 JS 建的。

实现（`workbench/dsh_bindings.py` + `workbench/web.py` + `static/index.html`）：

- `_extract_css_text` 顺带解析 `skinAssetUrl("hash.webp")` 常量 → 图片变量表 + 立绘 src；
  `--maid-palace-art` 明暗双值从 `dark ? DARK : LIGHT` 三元式提取。
- `GET /skin-assets/{skin_id}/{file}` 按插件 `assets/runtime/manifest.json` 白名单提供插画，
  `skin_asset()` 校验 64 位哈希文件名 + manifest，缓存字节（不可变资源）。
  注意 manifest 是**数组**，不能复用只收 dict 的 `_read_json()`（曾因此全 404）。
- `skin_meta` 新增 `characters/trims/bottom_trim/corners` 字段；前端 `thSkinDom()` 注入舞台、
  立绘容器、上下花边、侧栏四角；`thSkinDomRemove()` 在换插件/卸载时清理。
- CSS 分四层：宫殿舞台 `z-index:0`（fixed）→ 工作台内容 `.app` `z-index:1` →
  立绘容器 `z-index:50`（pointer-events:none）→ 花边 `z-index:60`。
  立绘层独立于舞台后必须补回定义在 stage 上的 `--maid-character-edge`，
  否则 `inset:0 var(--maid-character-edge)` 失效、宽高归零（曾因此立绘消失）。
- 注入的 `--xxx-art` 变量声明**必须带分号**，否则整条声明失效（曾因此背景全无）。
  适配 CSS 放在提取的 CSS **之后**，否则同选择器被原始 `position:absolute;z-index:0` 覆盖。
- 立绘采用插件「对话中」态尺寸（62%/58%，窄屏 44%/40%），既还原视觉又不遮挡任务列表。
- **额外修复**：前端 `thApply()` 一直被调用却从未定义——所有主题按钮（含原生七套）都失效。
  补上后 localStorage 持久化 + data-theme/data-mode 设置才真正生效。

无头 Chrome 截图验证：宫殿背景、左右鲸鱼娘立绘、顶部蝴蝶结蕾丝、底部花边、
深蓝侧栏全部显示；切换默认主题后装饰层正确移除，未影响原生配色。

立绘透明度按用户反馈从 0.88 下调到 **0.18（左）/ 0.2（右）**——工作台是满宽任务列表，
立绘原本盖住卡片文字，降为水印级后内容清晰可读；立绘层带 `pointer-events:none`，不拦截点击。
如需其他档位，改 `dsh_bindings.py` 的 `stage_css` 中 `[data-maid-character]` 的 `opacity` 即可。

## 27. 群讨论「圈人」：飞书@人 / 网页@提及 / 结果@通知 / 主持人多人点名（2026-12-17）

四个场景一次打通，核心是飞书用户 open_id ↔ 系统人员 Agent 的映射（存 `people.custom.feishu_open_id`，
不被材料重分析冲掉；飞书 @ 时按姓名自动匹配并回填空绑定）：

- **映射层**（roles.py）：`find_by_name / find_by_feishu / people_for_mentions`；`PersonIn` 与人员门户
  编辑表单新增「飞书 open_id」字段（选填）。
- **飞书@人参与讨论**（imgateway.py）：`Incoming` 增 `mentions / chat_type`，`parse` 提取飞书
  `event.message.mentions`；`_augment_with_mentions` 把 @ 的人翻成 engine 能懂的「成员：/点名：」——
  开群指令补 `成员：张三、李四`，发话题补 `（点名：…）`；只 @ 1 人时 group_create 自动补足成员但保留被 @ 的人。
- **网页@提及**（index.html）：讨论输入框输入 @ 弹成员候选（↑↓选择、Enter 确认、Esc 关闭），
  `gdParseMentions` 把 @姓名解析成 pinned 传后端；后端 `post_topic(gid, content, pinned)` 把点名成员
  存到 `discussions.pinned`（老库 ALTER 补列，MySQL TEXT 无默认值需回填），`run_round` 注入主持人
  prompt 强约束优先圈这些人、消费后清空。
- **结果@通知**（dispatch.py）：`_deliver` 增 `feishu_at`，`discussion()` 收集本轮发言/回应成员的
  feishu_open_id，飞书正文前拼 `<at open_id>@姓名</at>`（仅飞书通道，其它通道不受影响）。
- **主持人多人点名**（discussion.py）：`_resolve_next_all` 支持一条点评里多个 `{{next:姓名}}`，
  chain 逐个让被点名者发言；主持人消息前缀 `〔圈人：A、B〕`，前端提成醒目 pill；点名无标记时
  纯规则兜底点第一个未发言成员。
- **验证**：人员映射/回填、点名持久化与清空、飞书 @ 标签拼接、engine 开群/发话题/推进解析、
  HTTP API 端到端、前后端全量语法检查均通过；重启后长连接 `connected:true`、分发 wechat+feishu 就绪。

## 28. 数据库配置 + 模型配置落本地配置文件（2026-12-17）

- **数据库配置** `workbench/data/db_config.json`（`WORKBENCH_DB_CONFIG` 可覆盖路径，权限 600）：
  `{"url": "mysql://root:***@host:3306/workbench", "external_url": ""}`。
  文件不存在时用 `.env` 的 `WORKBENCH_DB_URL` / `WORKBENCH_EXTERNAL_DB_URL` 种一份（升级迁移一次），
  之后以文件为准；`url` 留空 = 本地 SQLite（`WORKBENCH_DB` 指定的库文件）。
  新增 `POST /api/database/config`（`{url?, external_url?}`，省略=不改、空串=清空）保存后热应用
  （`setup` 校验 + `dbio.reset()` + `init_db()` + `ExternalDB.reconfigure()`；连不上自动回滚旧配置），
  数据库页新增「本地配置文件」卡片可填写/清空并显示文件路径；`/api/database` 新增 `config_file`、`config`（掩码）。
- **模型配置** `workbench/data/model_config.json`（`WORKBENCH_MODEL_CONFIG` 可覆盖路径，权限 600）：
  `models`（key/name/provider/base_url/model/api_key/temperature/max_turns/enabled/is_default/note/source/updated_at）
  + `waves`（六波次路由）+ `llm_allowed`（门户总开关）。`models.py` 从直接读写 MySQL 表改为本地 JSON 台账，
  首次加载自动从旧库 `model_configs` 表与 `app_settings`（`models.waves` / `portal.llm_enabled`）迁移；
  其余功能设置（`rules.seeded`、飞书云文档凭证等）仍留在库里的 `app_settings`（`get_setting/set_setting` 特殊键走本地文件，其余照旧走库）。
  公开 API 不变（`list_models/get_model/resolve/upsert_model/delete_model/set_default/set_llm_allowed/wave_map/set_wave`），
  删除模型时同步清掉 `waves` 中指向该模型的引用；`/api/models` 新增 `config_file`，门户模型面板显示该路径。
- 新增 `workbench/localfile.py`（路径解析 / 容错读 + `.broken` 备份 / 临时文件 + `os.replace` 原子写 + 0600）。
- 修复：`persona.py` 中 `_handle_rules` 改成 async 后 `handle()` 的 `fallback()` 仍同步调用导致离线对话/门户自测失败，改为 `await fallback()`。
- 自测隔离：`portal_selftest.py` 与 `llm_selftest.py` 波次段分别设置 `WORKBENCH_DB_CONFIG` / `WORKBENCH_MODEL_CONFIG` 指向临时目录，不碰正式配置。
- 验证：`py_compile` 全量通过；`llm_selftest` 23/23、`portal_selftest` 60 项全过；
  测试服务实测 `/api/models`（6 个模型/默认 deepseek-flash/waves/llm_allowed 迁移正确）、
  `/api/database`（config_file+掩码）、新增/设波次/删除临时模型落盘且掩码不回传明文 Key、
  主库 MySQL↔SQLite 热切换往返成功并恢复、非法 URL 返回 400。

### 28.1 群聊发消息支持上传文件 / 上传图片 / 引用项目文件（2026-12-17）
- 群聊输入栏左上「＋」由直接弹文件框改为弹出菜单：**📎 上传文件**（pdf/doc/docx/md/txt/html 等）、**🖼 上传图片**（png/jpg/gif/webp/svg 等）、**📁 引用项目文件**（弹窗搜索当前空间文件，点选插入）。
- 上传仍走 `POST /api/upload`，落在空间 `attachments/`，文档自动进索引；输入框插入 `[附件] attachments/…（已进索引）` 或 `[图片] attachments/…`。
- 引用项目文件：新增 `GET /api/project/files?q=&limit=&ws=`（优先查 `code_files` 索引，无结果时 2 秒预算扫盘兜底），点选后输入框插入 `[文件] 相对路径`。
- 群聊用户消息渲染 `gdUserBody`：`[图片]` 行显示可点击缩略图（原图新窗口打开），`[附件]` 行显示附件下载 chip，`[文件]` 行显示项目文件 chip（点击弹 `openFile` 预览）。
- 保留原有粘贴截图、拖拽文件上传；`pickUpload(target, kind)` 按类型限制文件选择器。
- **输入框附件条（2026-12-17 修正）**：上传/引用后不再往文本框塞 `[附件] …` 文本，改为输入框上方 `gdAttTray` 内显示附件 chip：图片显示缩略图（点击看原图）+ ×，文档/引用文件显示 📎/📄 文件名 chip + ×；发送时再把 `[图片]/[附件]/[文件]` 标记行拼到正文后提交，消息气泡渲染不变；切换群清空待发附件。仅附件无文字也可发送。
- `/api/upload` 放宽为**任意文件类型**（≤20MB）：图片 `kind=image`，可解析文档 `kind=doc`（自动进索引），其余类型 `kind=file`（仅作附件保存，不索引），输入框和消息里仍按 `[附件]` 渲染为下载 chip。

### 28.2 圈人只让被 @ 的人输出（点名直答，2026-12-17）
- 群里发消息 `@某人` 后：本轮改为**点名直答**，`order = 被 @ 的成员`，只有被 @ 的人发言，不再全员轮流/主持人开场/主持人圈人续聊/组内追问/个人边界总结/主持人总结，也不再解析被 @ 成员回复里的 `{{ask}}` / `{{done}}` 去拉其他人。
- 被 @ 成员的提示词改为「发起人本轮只 @ 点名了你，请直接回应…不要替其他成员作答」；未点名时保持原流程不变。
- `pinned` 消费后清空增加比对：若本轮进行期间又有人发起了新点名，则保留新的 pinned 不被旧轮清掉。
- `dispatch.discussion` 在没有主持人总结（`summary=None`）时改用「点名回应：姓名：内容」汇总推送，不再显示「（无内容）」。
- 前端：`gdStep` 忙碌文案在圈人时显示「已圈人：仅被点名的 N 人回复，其他人不发言…」，发送 toast 显示「等待被点名成员回复…」；`tools.py` 的 group_topic 回执改为「已点名：本轮只让这 N 人发言」。
- 验证（临时库 + mock `_speak`）：round_robin / free / host_picks 三种模式下点名 1 人都只有该人 1 次调用、产出仅 1 条 speech、无 personal/summary/host 消息、pinned 清空、轮次+1；点名 2 人只这 2 人输出；不点名时原流程（全员 + host + 个人总结 + 主持人总结）不变；`llm_selftest` 23/23、`portal_selftest` 60/60 通过。

### 28.3 主题偏好持久化（桌面端重开不掉，2026-12-17）
- 根因：pywebview `start()` 默认 `private_mode=True`，每次启动清空 WKWebView 本地存储（localStorage），`wb_theme` / `wb_theme_mode` 每次打开都丢。
- `desktop.py`：`webview.start(private_mode=False, storage_path=DATA_DIR/"webview")`，保留 webview 本地存储。
- 双保险（服务端落盘）：`config.py` 新增 `ui_config_path/load_ui_config/save_ui_config` → `data/ui_config.json`（`WORKBENCH_UI_CONFIG` 可覆盖，权限 600），字段 `theme`（default/claude/deepseek/parchment/forest/dusk/rose/dshskin）+ `mode`（auto/light/dark）。
- `web.py`：`GET/POST /api/ui/prefs`（POST 可只传 theme 或 mode，非法值 400）；`GET /` 把当前偏好注入 `window.__WB_UI_PREFS__` 再进主脚本，首屏无闪烁。
- `static/index.html`：`thApply/thDarkSync/thUnloadSkin/thInit` 在 localStorage 无值时回退 `__WB_UI_PREFS__`；`thSetTheme/thSetMode` 同时 `POST /api/ui/prefs`（`thPrefsSave`）。
- 验证：临时服务 8799 实测 GET 默认、POST dusk/dark 落盘 600、`/` 注入同步更新、非法主题/模式 400、单字段更新保留另一项；`portal_selftest` 60/60、`llm_selftest` 23/23；已重新 `./build-dmg.sh` 出包（13:43）。

## 29. 自动化任务页面：定时规则 + 服务端真实到点执行（2026-12-22）

新侧栏视图 **「⏱ 自动化任务」**：定义「名称 + 到点执行的指令 + 定时规则」，
服务每 20 秒巡检一次，到点**真实触发执行**并落运行历史——不再只有手动触发。

### 29.1 调度与执行模式

| 项 | 值 | 说明 |
| --- | --- | --- |
| 调度类型 | `interval` / `daily` / `weekly` / `cron` | 每 N 分钟 / HH:MM / 周几 HH:MM / 标准 5 字段 cron（croniter）；daily/weekly 内部转 cron 统一算 `next_run_at`（本地墙钟 `YYYY-MM-DD HH:MM`，可字典序比较） |
| 执行模式 | `offline`（默认） | `engine.handle(use_llm=False)` 走聊天指令同一套规则解析 + 工具，零费用；独立会话 `automation:{id}`，不污染聊天记录 |
| | `auto` | 建带 `[定时]` 前缀、`source=automation` 的真实任务 → `runner.start` 实际执行 → `runner.wait` 等结束（`WORKBENCH_AUTOMATION_TIMEOUT` 默认 1800s）；成功后任务标记 done，失败保留 todo；**模型不可用记 skipped 不静默降级 dry** |
| 审批 | 复用 runner smart 策略 | 低风险自动放行、高风险挂审批卡 + 通知、超时默认拒绝；自动化模块不做任何新的自动批准 |
| 错过补跑 | 最多 1 次 | 靠 `next_run_at <= now` 判定触发后立刻前移，停机期间天然只补最近一次 |
| 历史保留 | 最近 500 条 | `automation_runs` 全局滚动清理（MySQL 不支持 LIMIT 子查询，用游标 id 实现） |

### 29.2 页面与 API

- 页面：列表（规则友好描述 / 执行模式 / 下次触发 / 上次结果 + 跳执行台）、新建/编辑弹窗
  （保存前「预览触发时间」显示未来 3 次）、运行历史面板（触发方式 / 模式 / 结果 / 耗时 /
  详情 / 执行台链接）、15s 轮询（`activate` 切走即停）；`/?view=automations` 深链可用。
- API：`GET/POST /api/automations`、`PATCH/DELETE /api/automations/{id}`、
  `POST /api/automations/{id}/run`（手动触发，后台线程立即返回）、
  `GET /api/automations/{id}/runs`、`POST /api/automations/preview`。
- 手动触发 offline 秒级完成；auto 可能跑几十分钟，结果去历史 / 执行台看。

### 29.3 落点与配置

- `workbench/automations.py`：表（`automations` + `automation_runs`，模块自管
  `ensure_tables()`，已注册进 `dbmigrate` 的 MySQL 迁移清单）、调度计算、CRUD、
  `fire()` / `tick()` / `_prune()`、审计（`automation_create/update/delete/fire`，
  actor=`automation:{id}`）、失败通知（`notify.emit("run", ...)`）。
- `web.py`：`_automations_cron()` daemon 线程（20s 心跳，启动序列里
  `automations.ensure_tables()` 预建表）；7 个 API 路由。
- `cli.py`：`wb automations list / add / pause / enable / run / remove / selftest`。
- 配置：`WORKBENCH_AUTOMATIONS`（默认 1，0=关调度线程，页面仍可管理）、
  `WORKBENCH_AUTOMATION_TIMEOUT`（默认 1800 秒）；`requirements.txt` 显式声明 `croniter>=2.0`。
- 自测：`wb.cmd automations selftest`（39 条断言：四类规则解析与 next_run、非法输入、
  CRUD 校验、tick 真实触发离线自动化、auto 无模型 skipped、暂停不触发、保留策略、审计）。

### 29.4 验证记录（2026-12-22）

`automations_selftest` 39/39；TestClient（临时 SQLite）建/预览/手动触发/历史/PATCH/DELETE
全通；8899 临时服务浏览器实测：UI 建立每 1 分钟离线自动化 → 预览显示未来 3 次 →
到 17:34 服务端调度线程**真实触发**（历史出现「定时 / 离线 / 完成 / 6ms」，next_run 前移到
17:35），页面 15s 轮询自动刷新，截图确认视觉与整体风格一致；`portal_selftest` 60/60、
`config_selftest` 通过（runner/docs/spaces/tree/trace 自测在 macOS 因 `/var`→`/private/var`
符号链接注册临时空间被拒，属迁移前就存在的平台问题，与本次无关）。

## 30. 灵活调用页 + 执行弹窗 + 输入框全局美化 + DSH 目录扩充（2026-12-22）

### 30.1 「本次补充指令」执行弹窗（任务 ▶ 执行 / 自动化立即执行共用）

- 任务列表的「▶ 执行」不再直接开跑，改弹 `#runMask`：任务名 + 执行方式（auto/dry/live）
  + **本次补充指令**（可选，⌘/Ctrl+Enter 提交，Esc 取消）。空指令 = 原直接执行行为。
- 自动化「立即执行」同样弹 `#runMask`（隐藏方式选择，用自动化自身的 exec_mode）。
- 后端：`automations.fire(auto_id, trigger, note="")` —— offline 非空 note 拼为
  `「{prompt}\n\n本次补充要求：{note}」`，auto 走 `runner.start(extra=note)`；
  `POST /api/automations/{id}/run` 收 `AutomationFireIn{note≤2000}`；
  CLI `wb automations run <id> --note "..."` 透传。同一条任务/自动化可反复带不同指令执行，
  每次一条独立运行记录。

### 30.2 灵活调用页（`/?view=flex`）

纯前端组合现有接口（`/api/tasks`、`/api/tasks/{id}/run`、`/api/runs?task_id=`），零新后端：
- 任务下拉（未完成任务）+ 方式选择 + 美化大输入框（自动增高，输入保留便于连发）；
- 不选任务 = 首行自动建 `[临时]` 任务再执行（复用 runStart 既有模式）；
- 下方「调用历史」按任务过滤展示历次运行（状态/方式/进度/时间/详情跳执行台），
  「去执行台看全部」带任务过滤跳转。

### 30.3 输入框全局美化

- 统一规则命中全部指令入口（`#chatInput/#runNote/#runCmdNote/#runTestNote/#gdTopicInput/
  #auPrompt/#flexInput/#rmNote`）：圆角 10px、聚焦 `--brand` 边框 + `--brand-soft` 光晕 +
  150ms 过渡，全部走主题变量（六主题 + 暗色自动生效）；
- `autoGrow()` 全局委托：所有 textarea 输入自适应增高（上限 180px 后内部滚动）；
- `.btn` 加过渡与 `:active` 按压位移，primary hover 改 `brightness(.93)`（替换硬编码
  `#255fd0`，暗色主题下不再串色）；修复 stray `var(--bad,#c0392b)` → `var(--danger)`。

### 30.4 DSH 插件目录：离线快照 3 → 1000 条

- 上游 `YELEBAI/dsh-plugin-marketplace`（2026-12 全量约 1.87 万条 / 25MB）实拉成功，
  取 **Star 前 1000 条原始条目**固化进 `workbench/dsh_snapshot.json`（1042KB，保持
  registry 原始 camelCase 形状——normalize 在加载时进行，存规范化形状会得 0 条）；
- 在线时仍自动拉取完整目录，快照只是离线兜底；工作台照旧只生成安装命令、不执行安装；
- `renderDsh` 目录表新增「主题」列（topics 前 3 个 chip，纯展示）。

### 30.5 验证记录（2026-12-22）

`automations_selftest` 41/41（新增带 note 触发断言）；node `--check` 通过；
TestClient（临时 SQLite）：`/?view=flex` 元素、带 note 的任务运行、带 note 的自动化触发、
`/api/dsh/plugins` 全通；8899 临时服务浏览器实测：灵活调用页对同一任务**连续两次带不同
指令执行**（运行 #1/#2 均完成并出现在调用历史）、待办「▶ 执行」弹窗带指令提交后跳执行台、
自动化「立即执行」弹窗带指令触发落历史（手动/完成/8ms）、截图确认聚焦光晕与自适应增高；
发现并修复 `#flexInput` 缺 `width:100%` 的宽度问题。

## 31. 电脑操作接入执行台 / 灵活调用的运行主体（2026-12-23）

此前「电脑操作」只存在于桌面版专属闭环（pywebview 原生确认弹窗），执行台与
灵活调用的 Agent 主体用不上。现在把 13 种操作包装成 OpenHarness 工具
（`workbench/computer_tools.py`，工具名 `computer`），经 per-run 注册表注入通道
（与 `.mcp.json` → MCP 工具同款，`_subset_registry(extra=)`）挂进运行主体。

### 31.1 执行中确认（0.2.9）

执行台、任务弹窗、灵活调用直接启动任务。需要权限时，界面显示运行编号、具体操作、参数、可选范围与倒计时。可在执行台重新打开暂缓的确认卡。超时不授权，批量批准和模型决策都不能代替这些选择。

- 在有提交的 Git 仓库根目录，交互式编程任务完成计划后，写入前选择独立分支、当前目录或停止。独立分支从当前提交创建，不含未提交改动。选择超时则停止。验证通过后单独确认是否提交并在本地快进合并，超时保留分支。
- 在 macOS 上可仅批准一次电脑操作。列出窗口、检查控件和查找文件还可以授权到本次运行结束。点击、输入、打开应用、联网、整理文件等仍需逐次确认。文件操作限制在当前代码空间，整理文件按确认时的清单执行。每次运行最多 8 次电脑写操作，系统辅助功能授权仍由 macOS 管理。
- 网页访问、联网搜索、自定义终端和外部 MCP 工具会单独申请。MCP 配置仍需事先信任。高风险写入和超出指定范围的写入也需要人工确认。
- 演练和无人值守的定时执行不会自行获得电脑权限。续跑重新申请。用户主动发起的桌面「电脑操作」保留原生确认。

详见[编程与交付指南](coding-workflow.md)。授权与拒绝记录在运行时间线。相关实现见 `run_permissions.py`、`runner.py`、`computer_tools.py` 和 `static/index.html`。

## 32. 内置定时收编进「自动化任务」：飞书自动写入 + 习惯提炼（2026-12-23）

两条游离的内置定时 daemon 线程（`wb-feishu-auto-cron` 60s / `wb-habits-cron` 按
env 睡眠）收编为「自动化任务」页的**系统内置行**，与用户自动化统一展示
下次执行 / 上次结果 / 历史史，可暂停启用、可调间隔；**不可删除、不可改指令**
（`remove` 抛错、`update` 只接受 sched_value/enabled）。

### 32.1 机制

- `automations` 表加 `kind`（user/system）+ `handler`（feishu_docs_auto /
  habits_distill）两列，`ensure_tables` 幂等迁移 + 播种（已存在的行不回写，
  保留用户暂停态）；间隔初值分别取能力页配置与 `WORKBENCH_HABITS_CRON`。
- **调度统一**：由 `automations.tick`（20s 心跳）驱动；旧两条线程已删除。
  `auto_tick` 内部的 last_tick 门与内容去重保持原样——20s 心跳多出的调用
  只会返回 not_due，不会双写；移除旧线程消除了双线程同时过 interval 门的
  TOCTOU 双推风险。**行为变化**：`WORKBENCH_AUTOMATIONS=0` 会连同这两项
  一起暂停；`WORKBENCH_HABITS_CRON` 只影响系统行的播种值。
- **双向同步**（interval / enabled 单一字段，两处视图一致）：
  自动化页改系统行 → 写穿 `feishu_docs.set_auto`（KV）；
  能力页 `set_auto` → 反向 `sync_system_schedule` 直写系统行（不回调，无递归）。
- `fire` 新增 builtin 路由：feishu 处理器归一化 auto_tick 结果（not_due /
  unconfigured → skipped，各类推送结果进 detail，任一 kind 报错 → failed）；
  habits 处理器调 `maybe_refresh(force=True)`，False → skipped。
- 前端：系统行带「系统」pill，无编辑/删除按钮，改用「间隔」按钮打开降级
  编辑器（名称 / 指令 / 调度类型 / 模式灰显，仅间隔与启停可调）；历史表
  模式列显示「内置」。

### 32.2 验证记录（2026-12-23）

`automations_selftest` **57/57**（新增 9 断言：播种幂等、系统行 builtin 模式、
间隔写穿 KV、能力页反向同步、系统行不可删、fire 飞书未配置 skipped、fire 习惯
ok/skipped、用户不能创建 builtin）；`computer_selftest` 15/15、`portal_selftest`
60/60、node `--check` 回归全过；8899 临时服务实测：API 返回两条系统行（每 30
分钟 · 内置任务），页面「系统」pill × 2、系统行无编辑/删除按钮，降级编辑器
（名称/指令灰显）改间隔 45 保存 → 行 sched_value=45 且 KV `interval_min=45`
双向一致。

## 33. 丝滑优化四件套：SSE 流式 / chat 审批闸 / 取消死角 / diff 预览（2026-12-23）

### 33.1 SSE 流式贯通

- **聊天**：`engine` 重构出 `_handle_core(..., on_event)`（LLM delta / 工具完成实时回调）
  与 `handle_stream()`（asyncio.Queue 桥接，done 帧在全部后处理——写历史 / 审计 / 摄取 /
  IM 分发——完成后发出，前端以 done 帧为准替换全文）；web.py 新增 `POST /api/chat/stream`
  （单行 JSON 帧，无裸换行）。前端 `sendChat` 改 fetch 流消费（打字机效果），失败回退旧
  一次性接口；**客户端断开不取消后台任务**（继续完成并落库，历史不丢）。
- **执行台**：`GET /api/runs/{id}/stream` —— 服务端每 900ms 增量读（经 `_IO_POOL`），
  推与 `/api/runs/{id}` 同形的帧（运行头 / 增量步骤 / think / 审批），15s 心跳注释防
  代理断连；前端 `streamRunLoop`（fetch 流）替代 1.1→15s 轮询，复用
  tlAppend / refreshThink / applyHead / renderApproval / mergeRunFrame（SSE 与旧轮询
  共用同一套帧合并），连续失败自动回退旧轮询；runOpen 重置回退标记。
- **不深改 _Writer 事件桥**：无现成线程→主 loop 桥接先例，侵入大；900ms 服务端快轮询
  已把感知延迟压到 ≤1s，DB 负载与原 1.1s 轮询相当。

### 33.2 chat 审批闸

`engine._run_llm` 的 `auto_approve`（全放行）替换为 `make_chat_gate`：走到
permission_prompt 即代表 checker 已判「需确认」——除 computer（本次显式勾选即授权）
外一律拒绝并审计（"chat 拒绝写操作，引导执行台"）；system prompt 追加说明引导语。
效果：task_delete / code_write / code_patch / code_mkdir / code_move / code_delete /
code_run / code_revert 这 8 个写操作在聊天里被拒（模型向用户转告并引导执行台），
只读与 _SAFE_WRITES 照常。修掉此前审计标记的 chat 裸奔问题。

### 33.3 取消死角修复

根因：`_consume` 只在引擎事件到达时 `w.check()`，LLM 流挂死（不再产事件）时
cancel_req 永远不被观察，运行永久 running。重构为 **pump + 有界等待**：引擎事件泵进
asyncio.Queue（连 CancelledError 也归一化转发），消费侧每 5s（`STREAM_POLL_SLICE`）
醒来 `w.check()` —— 取消延迟 ≤5s；空闲超过 `WORKBENCH_STREAM_IDLE_TIMEOUT`
（默认 180s，env 可调）→ 取消泵 → RuntimeError「模型流超过 Xs 无输出」；整次运行
墙钟超过 `WORKBENCH_RUN_MAX_SECONDS`（默认 1800s，`_Writer.deadline`）→ 终止。
超时 / 取消都走既有 `_Cancelled`/failed 收尾（备份保留）。实测：挂死流 + 2s 取消 →
**_Cancelled @5.0s**；挂死无取消（IDLE 调 8s）→ RuntimeError @10.2s。
前端 runHead 新增「停止并改指令」：cancel → runOpen → 聚焦指挥台输入框，
衔接既有 runGuide 的 cancelled→resume 分支。

### 33.4 diff 预览

- **审批卡 code_write 真 diff**：`_tool_input_text` 增加 root 参数——code_write 审批
  时读磁盘现状做 `_compact_diff(before, content)`（新建文件退回「开头」预览；越界 /
  读取失败安全回退），前端 parseApprovalDetail 已渲染【diff】段零改动。
  **顺带修掉一个隐藏 bug**：两个顶层 `diffHtml` 同名遮蔽——审批卡的 diff 渲染实际
  调到链路页的对象版，一直显示「没有文本差异」；文本版更名 `diffTextHtml` 后修复。
- **时间线 diff**：`_consume` done 分支检测工具输出「写入 #N」→ 追加 kind=diff 步骤；
  前端 stepHtml 渲染「📄 查看这次改动的 diff」按钮 → `/api/changes/N/diff`（复用
  codewrite.diff 后端）→ treeMask 弹窗展示 unified diff（复用链路页 diffHtml）。

### 33.5 验证记录（2026-12-23）

单测：正常流 pump 消费 ✓（你好，世界）、挂死+2s 取消 → _Cancelled @5.0s ✓、
挂死无取消（IDLE=8s）→ RuntimeError @10.2s ✓、code_write 真 diff / 新文件回退 /
越界回退 ✓、`/api/chat/stream` 离线路径 done 帧含完整权威载荷 ✓。回归：automations
69/69、portal 60/60、computer 15/15、agent_shell harness 33/33、node `--check` ✓。
浏览器：run SSE 帧形（run 头 + 13 步 + approval → final）✓；时间线 diff 按钮 → 弹窗
unified diff 渲染（+/-着色 / 备份提示 / 零 JS 错误）✓；chat SSE done 帧渲染回复 ✓；
新函数全部挂载 ✓。

## 34. 给角色配置技能（人员 Agent 运行时生效，2026-12-23）

角色（推导自 business 材料）此前只定义页面 / 工具 / 数据边界；技能只在任务级
生效（match 自动匹配 + 手工 attach）。现在角色可以**配置技能**：该角色人员的
Agent 运行任务时按配方执行，新建任务自动附加角色技能。

### 34.1 存储与配置

- 新表 `role_skills`（role_key / skill_id / priority / enabled），独立于 people 行
  ——`roles.analyze()` 全量重建人员不会冲掉角色技能配置；`skills.ensure_tables()`
  幂等建表，已注册进 dbmigrate 与启动序列。
- 配置入口：门户设置新 tab「角色技能」（角色分组列表 + 角色下拉 / 技能下拉 /
  优先级绑定，仿组内规则编辑器）；CLI `wb people skill-add / skill-remove /
  skill-list --role <key>`；API `GET/POST/DELETE /api/role-skills`（校验技能在
  目录中、重复绑定幂等）。
- 人员详情新增「生效技能」卡（该角色配置的技能清单与适用 / 产出说明）。

### 34.2 生效链路（注入 + 自动附加，角色配置优先）

1. **persona 提示词**：人员 Agent 定义新增「角色技能」段（名称 / 适用 / 产出约定
   紧凑清单），受能力中心「技能配方」总开关约束；
2. **建任务自动附加**：该角色人员新建任务时，在角色技能池内按任务标题匹配，
   命中即 `skills.attach`（复用现有配方写入与执行链路；无命中不强制）；
3. **执行台运行**：`_context_pack` 按任务负责人 → 角色 → 技能池匹配，命中角色
   配方则**优先注入并跳过全局技能匹配**（`capabilities.context_block` 新增
   `without` 参数），无负责人 / 无绑定 / 无命中保持现有全局行为。

边界：配方仍是文字约束，不改变工具白名单 / 页面白名单 / 数据范围 / 审计；
computer 等写类操作照走审批闸。

### 34.3 验证记录（2026-12-23）

`portal_selftest` **70/70**（新增 11 断言：绑定排序 / 池内匹配命中角色技能 /
池内不匹配 None / 重复绑定幂等 / 未知技能拒绝 / persona 提示词含角色技能段 /
建任务自动附加 + 配方块 / 解绑清空）；automations 69/69、computer 15/15、
node `--check` 回归全过；CLI 冒烟 skill-add/list 正常；8899 临时服务实测：
profile 返回 role_skills、prompt 含角色技能段，人员详情「生效技能」卡与门户
设置「角色技能」tab 渲染正常（截图确认）。

## 35. 第二轮优化检测：收编/角色技能/电脑操作/SSE 的新增问题（2026-12-23）

两轮针对性审计（后端新增 + 前端新增，逐行核对）+ 全量回归。发现并修复：

### 35.1 已修复

- **P1 技能开关被绕过**：能力中心关掉「技能配方」后，runner 的角色技能注入
  （`_role_skills_recipe`）不检查总开关，照常注入。已加 `capabilities.enabled("skills")`
  闸（实测开=注入 / 关=不注入）。
- **P1 chat 电脑操作分级**：勾选后 chat 主体可调 computer，但 organize 需要的
  `approved_moves` 快照只在运行授权链设置——chat 里必死循环还白扣写预算；
  move/organize/mkdir 属高风险文件变更。已在 `computer_tools.execute` 按上下文
  分级：无 run_id（聊天/灵活调用）时这三类直接拒绝并引导执行台（预算扣减移到
  检查之后）；runner 路径照旧走审批卡。
- **P1 预算键不匹配**：`budget_key` 空 session 归一为 `session:chat`，而 reset 用
  `f"session:{session_id}"`（空值= `session:`）→ reset 永远打不中、预算跨会话共享
  耗尽。新增 `chat_budget_key` 归一化函数，两处共用。
- **P1 SSE 闸丢帧**：`/api/runs/{id}/stream` 只在有新步骤时推帧——终态与最后一步
  分两个事务落库，终态帧会被丢，前端停在「运行中」；流式 think 更新同样被吞。
  服务端改为 steps/think/终态 任一变化即推；前端 final 帧兜底全量合并一次。
- **P1 AbortError 误降级**：`streamRunLoop` 的 catch 不区分主动 abort——切视图 /
  隐藏标签都会触发「永久回退轮询 + 幽灵 1.1s 轮询器」。已按 AbortError / signal
  aborted / 非当前视图 三重守卫，真故障才回退。
- **P1 存储型 JS 逃逸**：角色技能面板的 `onclick="unbindSkill('${esc(...)}')"`——
  `esc()` 不防 JS 字符串逃逸，skills.manual.md 的 `- id:` 用户可写（40 字符无字符集
  限制），可注入存储型 XSS。改为 `unbindSkillById(数字主键)` + 新增
  `DELETE /api/role-skills/{rid}` 按主键删除。
- **P2 修掉**：automations `ensure_tables/_seed_system` 并发重复播种（加锁）、
  `update()` 与 tick 回写竞态（`_update_lock` 串行化）、role_skills 并发重复绑定
  （加锁）、飞书系统行间隔被静默钳回 1440（页面上限对齐 1440）、习惯行间隔可设
  1 分钟（钳 ≥10 且 `_run_builtin` 改 `maybe_refresh(force=False)` 保留防抖）、
  chat 流无兜底超时（`WORKBENCH_CHAT_MAX_SECONDS` 默认 900s）、`_consume` 滞留
  FIFO 串卡（进消费前清理）、openWriteDiff 摘掉共享弹窗 mdview（md 写入点恢复）、
  sendChat 连发互覆（busy 守卫）+ reader 泄漏（finally cancel）、automations.js
  au-state 未转义、runStopGuide 800ms 聚焦竞态（S.runSel 校验）。

### 35.2 遗留（明确搁置，按需再做）

- 多进程部署下 automations tick 无跨进程租约——**阻塞原因（2026-12-24）**：
  当前确认单进程部署，租约机制无真实场景可验证，做出来是投机代码；
  等真实出现多进程部署需求再做。
- chat/role-skills/automations 系列写接口无鉴权（与全站一致，对外发布前需统一加）
  ——**阻塞原因（2026-12-24）**：鉴权方案（统一 token / 网关层 / 中间件形态）
  需要用户拍板；服务当前只监听本机，投机实现安全相关代码风险大于收益。
  用户给出方向后可立即排期。
- （2026-12-23 移出两条，处置见 §38）`role_of` 同名漂移：people.name 自 schema
  起就是 UNIQUE，同名行插不进去，取行顺序已无意义；build-exe.cmd 版本自增已同步。
- （2026-12-24 移出一条，处置见 §39）MemorySaver checkpoint 历史版本随轮次增长：
  已换成按线程只保留最近版本的 `_BoundedMemorySaver`。
- （2026-12-24 移出一条，处置见 §40）persona LLM 路径建任务不走角色技能自动附加：
  已在 `_ScopedTool.execute` 挂上与规则路径同源的钩子。

## 36. 放宽编程链路的刚性框架，与检索召回上下文对齐（2026-12-23）

反馈：规划/执行框架约束太死，与向量检索提供的自由形态上下文不搭——
上下文包给的是按相关度召回的自由素材，规划 agent 却被逼着做槽位填充，
一不合规整组拒绝、静默降级到关键词模板，检索结论整个作废。两层一起放宽。

### 36.1 规划层（`_DECOMPOSE_SYSTEM` + 解析校验）

- 条数 2–6 → **1–8 条跟着任务和证据走**：上下文包落点单一时 1 条也可以，
  不为凑数拆条；`conclude_prompt` / `reformat_prompt` 同步。
- 去掉「至少一半条目瞄准代码」的比例硬约束，改为原则句「任务要改代码时
  以代码改动为主」；needs_code 时清单至少一条代码条 + 交付闸门照旧兜底。
- 「代码条 files 必须非空」改为：优先从上下文包召回里挑落点，检索已明确
  指向的直接采用；上下文包升格为**首要依据**，条目优先落在召回证据指向的
  位置，与核实结果冲突时以核实为准并在条目里说明。
- 诊断轮次放宽：证据已充分（落点、口径都清楚）时直接进清单，不为核对而核对。
- 验证命令白名单保留，措辞放宽：诊断阶段定不下命令的写成明确验收标准。
- JSON 契约保留（解析依赖），措辞放宽为「最后一条消息末尾给出 JSON 数组」。
- `_norm_plan_array`：条目 text 400→600 字、files 6→8、docs 4→6；
  `_item_targets` / `_item_docs` / `_checklist_of` / `_item_context`（文件 6→8、
  文档 2→3、clip 4500→6000）同步放宽。
- `_plan_actionable`：由「过半条目无动作动词整组拒绝」放宽为「**全部条目既无
  动作也无代码落点才拒绝**」——检索召回的自然形态里落点本身就是有效信息；
  裸路径全条拒绝、needs_code 时必须有代码条两条保留。
- 离线基线 `_plan_for` 步数上限 6→8。

### 36.2 执行层：越条补料

- `_item_prompt` / `_live_prompt` 不再写死「不要提前做后面的条目」：相邻待办
  条目与本次改动强相关且顺手可完成（如同文件小改）时可以一并完成，
  简报里逐条注明完成了哪几条。
- 新增 `_mark_spillover_done`（`_coverage_gaps` 之后）：每条 verdict 落定后，
  把 targets 全部被本轮真实写入覆盖、kind 匹配的 pending/partial 条目直接标
  done（note「随第 N 条一并完成」），写入路径记到条目上——续跑时 checkpoint
  指纹按这些路径核对，不重跑。宁可漏认（该条照常执行）也不误认（漏执行），
  回复里说完成了但没有写入的一律不认。派发循环每条处理后调用，
  循环已有的 done 跳过逻辑自然生效。
- 底线不动：`_delivery_gate`、`_item_verdict` 真实写入判定、零写入重试、
  `_coverage_gaps` 事后核对、子任务清单必须覆盖、规划 agent 只读、
  验证命令白名单本身。

### 36.3 自测与隔离修复（macOS 环境问题）

- runner_selftest 新增越条认账用例（全覆盖认账 / 不全覆盖不认账 /
  partial 补齐认账）；「过半无动作被拒绝」改为新规则断言；裁剪上限断言 400→600。
- runner/trace/tree/docs 四个自测补 `settings.index_db_path` 临时隔离——
  原来只隔离主库不隔离索引库，临时空间号会串到生产 index.db 上
  （locate 拿生产空间的 chunks、根目录对不上而返回空）。
- runner_selftest 隔离 `WORKBENCH_MODEL_CONFIG`——本机配了真实 Key 时
  `_live_ready` 判可用，「测试入口要求 live 能力 / 未配置 Key 时 live 不可用 /
  run 列表」等用例变成环境依赖。
- macOS 临时目录三处修复：`/private/var` 会被 `validate_root` 判成系统目录、
  `/var` 符号链接导致子路径比对 ValueError——runner/trace/tree/docs 的临时目录
  改放项目目录（与 delivery_selftest 同模式），runner_selftest 结束时清理临时目录。

### 36.4 验证

runner **168/168**（原 164 + 4 个环境性失败经隔离修复转绿）、delivery 11/11
（跳过 1 个需 WB_TEST_OS=1）、trace **34/34**、tree **48/48**、docs **34/34**。

## 37. 通知美化 + 版本号显示（2026-12-23）

反馈：通知太丑，版本号没地方看。改动全在 `workbench/static/index.html`（CSS + JS），
不碰后端；打包版需重新打包才能看到（源码实例 / dev 直接生效）。

### 37.1 版本号显示

- 版本从 `/api/desktop/profile`（不碰数据库）取一次，填两处：侧栏底部新增
  「Workbench v0.2.14」一行（`#footVersion`）；通知面板标题旁加小角标
  （`#ntfVer`，`.ntf-ver`）。取不到就留空，不影响页面。

### 37.2 右下角浮层（`.ntf-toast`）重做

- 原来是「加粗标题 + 一截正文」的裸盒子（正文 max-height 36px 硬裁）。
  重做为：头部一行 = 事件图标（按 event 配色：approval 红、run/task 品牌蓝，
  其余品牌蓝底）+ 标题（超长省略）+ 事件标签（着色）+ 关闭按钮（`✕`，
  `stopPropagation` 不触发跳转）+ 正文三行 `-webkit-line-clamp`。
- 入场动画改为位移+缩放；宽度 320→340；深浅色都走主题变量
  （`--brand-soft`/`--danger`/`color-mix`），无硬编码底色。
- 事件图标表 `NTF_EVENT_ICON`（任务 ✓ / 执行 终端 / 审批 ⚠ / 验收 盾 /
  讨论 气泡 / 测试 烧瓶 / 系统 铃），标签复用 `NTF_EVENT_SHORT`。

### 37.3 通知中心列表

- 条目的「任务/执行/审批…」小标签加 `data-ev`，审批红、执行/任务蓝，
  与浮层配色一致。

### 37.4 验证

- 内联脚本 `node --check` 通过；起隔离实例（`WORKBENCH_DATA_DIR` 临时目录 +
  `WORKBENCH_DB_URL=""`）实拍确认：侧栏底部与面板角标显示 v0.2.14、
  浮层按事件配色渲染（approval 红 / run 蓝）、关闭按钮可用。
- 已知既有行为：「测试通知」按钮走 `ntfLoad(true)`（silent），刻意不弹应用内
  浮层（只发系统原生）；本次未改，要看浮层效果走真实事件。
- runner_selftest 168/168（selftest 不钉 index.html 内容）。

## 38. 打包版本自增双端同步 + 遗留项处置（2026-12-23）

本轮定时优化（§35.2 遗留清单）落地一条、消解一条，都是小步改动。

### 38.1 build-exe.cmd 同步版本自增

- 现状：`build-dmg.sh` 每次构建前把 `workbench/__init__.py` 的补丁版本 +1，
  Windows 的 `build-exe.cmd` 没有这步——两边产物版本号长期不一致。
- 改法：把 dmg 脚本里的内联自增逻辑抽成共享的 `packaging/bump_version.py`
  （单一路径从仓库根目录运行，缺文件 / 无 `__version__` 都给干净报错），
  两个脚本都调它：dmg 脚本由 heredoc 换成一行调用（行为不变），
  cmd 脚本在 PyInstaller 之前插入 `python packaging\bump_version.py` +
  `if errorlevel 1 exit /b`（沿用脚本既有错误处理风格）。

### 38.2 消解：`role_of` 同名人员取行漂移

- 排查结论：`people.name` 从建表 DDL 起就是 `UNIQUE NOT NULL`
  （roles.py:99），门户新增还做同名拒绝（portal_selftest「同名人员被拒绝」），
  同名行在库层面插不进去；只读查了生产库确认无同名行。因此
  `role_of` 的 `ORDER BY id DESC` 与 `find_by_name`（id ASC）不存在
  取行分歧，遗留条目的结构性前提已消失——不改代码，标记消解。

### 38.3 验证

- `bash -n build-dmg.sh` 通过；`packaging/bump_version.py` 在项目根下的临时
  目录实测：0.2.14 → 0.2.15、0.2.0 → 0.2.1、缺文件时打印友好错误并 exit 1；
  临时目录已清理。cmd 脚本无法在 macOS 上执行，按既有风格目检
  （echo / `if errorlevel 1 exit /b %ERRORLEVEL%` 与下方 PyInstaller 段一致）。
- 本条不触碰任何运行时代码（只有打包脚本 + 新增 packaging 脚本），
  无相关自测需要跑；后续跑一次真实打包即端到端验证（会消耗构建时间，
  不在本轮离线范围内）。

## 39. MemorySaver checkpoint 历史版本有界化（2026-12-24）

§35.2 遗留：「MemorySaver 的 checkpoint 历史版本仍随轮次增长（消息已修剪）」。
本轮定时优化落地，改动全部在 `agent_shell/core.py`。

### 39.1 问题

图内已用 RemoveMessage 把 state 的 messages 修到 `MAX_STATE_MESSAGES=40`，
但 langgraph 的 MemorySaver 每个超级步都往
`storage[thread][ns]` 写一份 checkpoint 版本且永不回收——这张串行图一轮有
7 个超级步（安全/规划/执行/终审等节点边界），20 轮的多轮会话会积累 ~140 份
checkpoint 版本（外加对应的 pending_writes 条目），长会话线性膨胀。

### 39.2 改法

- 新增 `_BoundedMemorySaver(MemorySaver)`（`CHECKPOINT_KEEP = 12`，与消息
  上限常量放一起）：覆写 `put()`，写盘后按插入序淘汰该线程最旧的版本，
  并同步清掉对应 `pending_writes` 条目。多轮记忆永远取最新一份版本，
  对话行为不变；代价是旧版本的 time-travel 查询会落空（工作台对话路径
  不使用该能力，已写进类 docstring）。
- `ShellAgent.__init__` 的默认 checkpointer 由 `MemorySaver()` 换成
  `_BoundedMemorySaver()`；外部注入 `checkpointer` 的路径（评测 / 持久化）
  不受影响。channel blobs 按频道版本去重共享，不随版本份数线性增长，
  不在本轮处理范围。

### 39.3 验证（全程离线、零费用）

- 复用 harness 的 ScriptedModel 跑真图 20 轮（同一 thread_id）：
  `storage_versions=12`（有界 ✓，原先约 140）；最新 checkpoint 的消息数 40
  （消息修剪与多轮记忆完好 ✓）；换 thread_id 线程隔离正常（7 份/轮 ✓）。
- 离线评测回归：`python -m agent_shell.harness --cases evals/cases.json`
  → 35 条用例，通过 33 / 失败 0 / 错误 0 / 跳过 2（live 用例），通过率 100%。
- 验证脚本为一次性临时文件（项目根目录下临时目录），跑完已删除。

## 40. persona LLM 路径建任务补上角色技能自动附加（2026-12-24）

§35.2 遗留：「persona LLM 路径建任务不走角色技能自动附加（离线规则路径已覆盖）」。
本轮定时优化落地，改动在 `workbench/persona.py`。

### 40.1 问题

人员 Agent 建任务自动附加角色技能的钩子只挂在离线规则路径（`_handle_rules`
里 `runtime.call("task_create")` 成功后调 `_attach_role_skill`）；LLM 路径
（`_handle_llm`）的工具跑在 QueryEngine 事件循环里，模型建的任务从未附加
角色技能——同一句话「加个任务：核对支付接口回归」，开关模型得到的行为不一致。

### 40.2 改法

- 钩子放在 `_ScopedTool.execute`：这是 LLM 路径每个工具调用的必经点
  （归属预检 → 执行 → 数据范围裁剪都在这里），裁剪后 `fake["data"]` 里就有
  结构化的 `task`，与规则路径读的是同一份数据形状。
- `name == "task_create" and fake.get("ok")` 时调既有 `_attach_role_skill`，
  复用同一函数（吞异常，附加失败不影响建任务）。两处行为从此同源：
  以后规则路径再怎么改，模型路径自动跟随。
- 角色未配置技能 / 池内无匹配时保持原行为（不附加），与规则路径一致。

### 40.3 验证（全程离线、零费用）

- portal_selftest 新增用例「模型路径建任务也附加角色技能」：直接驱动
  `_ScopedTool.execute`（不经模型，`task_create` 的 execute 不依赖 context），
  断言 `skill_of(新任务) == "review"`，与既有规则路径用例共用同一角色绑定。
  结果 **71 通过 / 0 失败**（原 70 + 新 1）。
- 无残留临时目录。涉及其他自测（runner/delivery/trace/tree/docs）未受影响
  ——本轮改动只在 persona 工具包装层，portal_selftest 是它的既有归属测试。

## 41. 自测临时目录清理补齐（2026-12-24）

本轮定时优化：35.2 两条剩余项仍按设计搁置（鉴权等方案拍板、多进程租约等真实
多进程需求），本轮从代码盘点里新发现一个小而实的点落地。

### 41.1 问题

自测临时目录都放在项目根目录下（macOS /var 限制所致），但清理不齐：
`docs_selftest` 的 finally 只恢复设置不删目录（每次跑完留 wb-docs-* /
wb-docs2-* 两个残留）；`delivery_selftest` 的模块级 TemporaryDirectory
依赖解释器退出时的 GC 兜底，实测会漏。项目根目录是「默认空间」的索引根，
这些残留会被下一轮索引当代码文件收进库。

### 41.2 改法

- `docs_selftest.py`：finally 里补 `shutil.rmtree(tmp/tmp2)`（补 shutil import）。
- `delivery_selftest.py`：`home` 创建后 `atexit.register(home.cleanup)` 显式清理，
  不再赌 GC（补 atexit import）。
- 其余自测盘点过：runner / trace / tree / portal / spaces / llm / automations
  已有显式清理，config / computer / desktop_startup 是 with 上下文管理，无需改。

### 41.3 验证（离线）

- `python -m workbench.docs_selftest` → 34/34 通过，跑完项目根无 wb-docs-* 残留；
- `python -m workbench.delivery_selftest` → OK（跳过 1 个需 WB_TEST_OS=1），
  跑完无 wb-delivery-* 残留。

## 42. code_move 目录索引修复 + 已知限制巡检（2026-12-24）

本轮定时优化把 §15「已知限制 / 下一步」里可落地的条目清了一遍：修复一条、
实测消解一条、标注两条过时，顺带修一个 spaces 自测的 macOS 崩溃。

### 42.1 修复：目录移动后索引全失效（§15.9）

- 原状：`codewrite.move_path` 对目录移动只调 `reindex_file(rel_src)`——它按
  精确路径清记录，旧子树的所有 chunk 残留、新目录下的文件全部未被索引，
  检索从此命中旧路径 / 命不中新内容。
- 改法：文件移动保持原两行 `reindex_file`；**目录移动改走一次
  `codebase.index_codebase(ws=ws_id)` 增量全量扫**——mtime 没变的文件不动，
  旧路径由既有过期清理删除，新文件被索引，全部复用现成机制。
- 验证（临时空间 + 索引库隔离，纯离线）：目录移动后旧路径 chunk=0、
  新路径 chunk>0、`code_search("TIMEOUT_CONST")` 命中 `pkg_moved/a.py`；
  文件移动回归不变；**runner_selftest 168/168**。

### 42.2 消解：doc_verify 全库校验慢（§15.10）

- 原记录 40–50 秒（13 秒是远端 MySQL 传 4 MB 正文）是 doc_chunks 还在
  远端 MySQL 时代的测量。实测当前真实文档空间全库校验 **4.8 秒**
  （299 篇 / 690 处引用，本地 SQLite），"只校验单篇请传 doc" 的提醒不再必要。

### 42.3 标注过时（§15.6 / §15.7）

- §15.6「暂无完整离线回归用例集」：自测套件已建齐（runner 168 / portal 71 /
  docs 34 / trace 34 / tree 48），条目标注过时。
- §15.7「没有 diff 预览」：已在 §33 落地（写前 diff 弹窗），AST 级重构仍无。

### 42.4 顺带修复：spaces_selftest 在 macOS 直接崩

- `wb-spaces-*` 临时目录还是用系统 /var，被 `validate_root` 判成系统目录，
  自测根本跑不起来（第 38 节修隔离时漏了它的位置）。与 runner/trace/tree/docs
  同模式补 `dir=Path.cwd()`。修复后 **40/40 通过**。

## 43. 每小时优化自动化：暂停（2026-12-24）

定时优化（§36–§42 六轮 + 本轮）触发暂停规则：连续两轮没有可安全落地的
优化点，按任务指令 CronPauseSelf 自行暂停。

- 已消化的记录点：persona LLM 路径角色技能附加（§40）、MemorySaver 有界化
  （§39）、code_move 目录索引（§42.1）、doc_verify 性能实测消解（§42.2）、
  build-exe 版本自增同步（§38.1）、role_of 同名漂移消解（§38.2）、
  自测临时目录清理与隔离补齐（§38.3 / §41）。
- 剩余两条遗留都需要用户输入才能动：写接口鉴权（等方案拍板）、
  多进程 automations 租约（等多进程部署的真实需求），阻塞原因见 §35.2。
- 恢复方式：Automations 页面恢复「每小时优化找到的优化点」；或直接把新的
  优化点 / 鉴权方案方向说一声，即可排期下一轮。
