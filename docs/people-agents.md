# 人员 Agent 门户 · 使用与实现说明

> 目标：给「业务需求 + 代码 + 数据库」三份材料，系统自动说清楚
> **每个人能做什么**，并为**每个人**生成一个可对话、能跳转页面、能查询、
> 且不会越权的专属 Agent。

入口：`http://127.0.0.1:8787/people`（主工作台侧栏也有入口）。

---

## 1. 分层与数据流

```
业务需求 materials/business.md ─┐
代码空间 WORKBENCH_CODE_ROOT ───┼→ materials.collect()  事实清单
数据库  内置库 + 外部只读库 ────┘        │
                                        ├→ roles.analyze()  人员 / 角色 / 能力矩阵
                                        │        └→ people 表（每人档案 + Agent 卡片）
                                        └→ persona.PersonaAgent  每人一个实例
                                                 ├→ engine.plan()     意图解析（离线）
                                                 ├→ runtime.call()    OpenHarness ToolRegistry
                                                 └→ navigate         页面跳转指令
                                                          ↓
                                          /people 门户  ⇄  /?view=xxx 工作台页面
```

新增文件：`workbench/materials.py`、`workbench/roles.py`、`workbench/persona.py`、
`workbench/static/people.html`、`materials/business.example.md`（示例材料）。
`web.py` 只追加端点；原有 `agent_shell/`、工具、任务逻辑一行未改。

> 默认状态下 `materials/business.md` **不存在**，仓库只带示例
> `business.example.md`。所以开箱时 `people` 表是空的，不会凭空出现
> 「张三 / 李四」这类演示人员；想看示例就先
> `cp materials/business.example.md materials/business.md` 再分析。

---

## 2. 三份材料怎么给

| 材料 | 默认位置 / 配置 | 系统读取什么 |
| --- | --- | --- |
| 业务需求 | `materials/business.md`（示例见 `business.example.md`）；`WORKBENCH_BUSINESS_FILE` 可改路径 | 页面清单、角色定义、人员名单、职责、业务目标 |
| 代码空间 | `WORKBENCH_CODE_ROOT`（默认 `D:/agent`） | `web.py` 的 `@app.get` 路由、`index.html` 的 `data-view`、37 个已注册工具、文件分布 |
| 数据库 | `workbench/data/workbench.db`；`WORKBENCH_EXTERNAL_DB_URL` 接业务库 | 表名/字段/行数、`tasks.assignee` 的负责人分布、每人任务数与完成率 |

`materials/` 目录里的 `.md` 也在代码空间索引范围内，所以业务需求本身也能被
向量检索到。

### 业务需求文档格式

按 `## 页面` / `## 角色` / `## 人员` 分段，行用 `|` 分隔：

```markdown
## 页面
- todo | 待办 | 查看、新建、领取任务 | create,complete,update,read

## 角色
- lead | 项目负责人 | pages=* | tools=* | scope=all | ops=* | 统筹分工与交付
- member | 执行人员 | pages=todo,doing,done,summary,code,people | tools=task_list,task_create,code_*,current_time | scope=own | ops=create,complete,update,read,search | 推进本人任务

## 人员
- 张三 | lead | 平台组 | 负责整体交付与架构决策
```

字段含义：

| 字段 | 说明 |
| --- | --- |
| `pages` | 可进入的页面 key，支持 `*` 和逗号列表；必须与代码里的真实路由取交集 |
| `tools` | 可调用工具，支持 `*` 与前缀通配 `code_*`；与 `ToolRegistry` 真实工具取交集 |
| `scope` | `own` 只看本人数据 / `all` 全部 / `team` 本部门 |
| `ops` | 操作集合：`read/create/complete/update/delete/export/print/query/search/index/memory`，`*` 为全部 |

**没有文档也能跑**：缺失时退化为内置最小角色，能力仍与真实代码取交集，
不会因此放行任何额外权限。

---

## 3. 「每个人能做什么」是怎么算出来的

1. **人员合并**：需求名单 ∪ 数据库 `tasks.assignee`。只在需求里出现的人
   （如客户方观察者）和只在数据里出现的人（临时负责人）都会被纳入。
2. **能力求交**：角色声明的页面/工具 → 与代码扫描出的真实页面、真实注册工具
   求交集；需求里写了但代码不存在的页面标记为「不可用」并给出警告。
3. **事实 KPI**：从 `tasks` 表按负责人聚合出任务数、已完成、未完成、完成率、
   活跃时间、标签分布，写进总结。
4. **生成总结**：自动拼出「姓名 · 部门 · 角色：职责。名下 N 项任务（完成率 X%）；
   可进入 N 个页面、调用 N 个工具，数据范围为……」。
5. **Agent 卡片**：从「全集 − 本人集合」反推出「不能做什么」，让边界可见。

结果落在 `people` 表，另有 `analysis_runs`（每次分析记录）与
`persona_messages`（每人对话历史）。

### 能力矩阵

`GET /api/roles/matrix` 返回「人 × 页面」矩阵；导出三种格式：

- `/api/roles/export?fmt=csv`（带 BOM，Excel 不乱码）
- `/api/roles/export?fmt=markdown`
- `/people/print`：A4 横向打印页，`@page` 设置、表格不跨页、每人职责卡片

---

## 4. 每个人的 Agent：`PersonaAgent`

`system_prompt` 由档案动态生成，可在门户页「查看这个 Agent 的定义」里直接看到，
也可 `wb.cmd people prompt 张三` 打印。执行期有三道真实闸门：

| 闸门 | 行为 |
| --- | --- |
| 工具白名单 | `plan()` 解析出的工具若不在本人白名单，直接拒绝并写审计，不执行 |
| 页面白名单 | 「打开 X 页」的目标不在可进入页面，拒绝跳转并说明可进入哪些 |
| 数据范围 | `scope=own`：读结果按 `assignee = 本人` 过滤并说明隐藏条数；写操作执行前预检归属；新建任务自动指派本人 |

越权不会「先执行再提示」：写操作在 `runtime.call()` 之前就完成归属校验。
每次调用与跳转都写入 `audit` 表，Actor 为 `persona:姓名`。

### 页面跳转

- 明确导航动词（打开 / 跳转 / 进入 / 切到 …）+ 页面名 → `navigation`
  带 `view / label / url / allowed / auto`。
- 前端收到 `auto=true` 时 1.6 秒后跳到 `/?view=stats` 等目标，也可点
  「留在本页」取消；主工作台会读 URL 参数切到对应视图，侧栏显示
  「返回 XX 的 Agent」。
- 工具结果里的 `view`（如「汇总」→ summary）只作为**建议页面**按钮，
  不会打断对话。
- 「看看已完成」这类取数说法不触发自动跳转，只返回数据。

---

## 5. 模型配置与应用

### 5.1 三个来源，一个入口

| 优先级 | 来源 | 存在哪 | 说明 |
| --- | --- | --- | --- |
| 1 | 门户里新增的模型 | `data/model_config.json` | 可多条、可设默认、可绑到人，Key 保存在本地文件 |
| 2 | `.env` 的 `OPENAI_*` | 进程环境 | 以只读条目 `env` 出现，不落库，避免 Key 被无意写进数据文件 |
| 3 | 都没有 | —— | 模型不可用，全部走离线规则 |

`models.resolve(key)` 是唯一取值入口：显式 key → 默认模型 → `.env`，返回里带
`ready / why / api_key_masked`，页面直接显示「可用 / 不可用 + 原因」，不用猜。
对外接口一律不返回明文 Key（`sk-****abcd`）。

### 5.2 两道开关，避免意外费用

| 开关 | 位置 | 作用 |
| --- | --- | --- |
| 门户总闸 | 门户设置 → 模型 → 「允许人员 Agent 调用模型」 | 关闭时**所有人**只用离线规则，一次 API 都不会发 |
| 个人开关 | 人员编辑 → 模型开关 `inherit / on / off` | `off` 明确不用；`on` 表示这个人需要模型，但**不能越过总闸** |

两者都满足、且模型 `ready`，才会真正调用 QueryEngine；否则降级为离线规则，
并在回复里说明原因（例如「门户未开启，走离线规则」）。

### 5.3 模型路径下闸门依然生效

`_ScopedRegistry` 只把该角色白名单内的工具交给 QueryEngine：

- 模型**看不到**白名单外的工具（`get()` 返回 `None`，schema 里也没有）
- `_ScopedTool` 在真正执行前做归属预检：`scope=own` 的人要让模型改他人任务，
  直接返回错误结果，不会「先改再说」
- 执行后按 `scope=own` 裁剪输出：模型只能看到本人数据，并被告知隐藏了多少条
- 回答里的 `{{open:stats}}` 由 `_extract_open` 解析，仍要过页面白名单

### 5.4 三个使用位置

| 位置 | 用哪个模型 | 开关 |
| --- | --- | --- |
| 通用聊天 `/api/chat` | 默认模型 | `.env` 的 `WORKBENCH_LLM=1` |
| 执行台「实际执行」 | 默认模型 | 模型可用即可（这是显式选择） |
| 人员 Agent 对话 | 该人绑定模型 → 默认模型 | 门户总闸 + 个人开关 |

---

## 6. 组内规则（全员 / 角色 / 本人）

规则是**文字约束**，注入每个人的 System Prompt；它不替代工具白名单与数据范围——
改规则不能让一个执行人员拿到 `db_query`。

| 层 | 作用范围 | 典型内容 |
| --- | --- | --- |
| `global` | 所有人 | 「涉及事实必须调工具，不许编造」「回答要给依据」 |
| `role` | 某个角色 key | 「负责人汇总先给结论和风险项」 |
| `person` | 某个人（ID 或姓名） | 「我只做后端任务，前端问题转给王五」 |

继承顺序固定为 全员 → 角色 → 本人；同层内按 `priority`（0–100）从大到小。
门户页「生效规则」卡片会显示每条的来源层，方便解释「这条从哪来的」。
首次启动会写入 3 条最小规则；用设置项标记，删完不会反复回来。

CLI：

```bat
wb.cmd rule list
wb.cmd rule add --scope global --title 口径 --content "回答里必须带任务号或文件名"
wb.cmd rule add --scope role --target lead --title 先结论 --content "汇总先给结论和风险项"
wb.cmd rule add --scope person --target 张三 --title 只做后端 --content "前端问题转给王五"
wb.cmd rule rm 7
```

---

## 7. 门户新增 / 编辑人员

门户设置 → 人员：填姓名、角色、部门、职责、数据范围、绑定模型、模型开关即可新增。
能力（页面、工具、数据表）**由角色重新取交集**，不能手写，避免「点两下给自己加权限」。

`analyze()` 是**合并式重建**，不会冲掉门户里的配置：

| 情况 | 处理 |
| --- | --- |
| 材料 / 数据库里的人 | 重建能力，保留 `model_key`、`llm_mode`、`enabled` 和手工改过的职责/部门/范围 |
| 门户手工新增的人 | 完整保留；角色若变了，能力按新角色重算 |
| 材料里已消失的人 | 保留档案但 `enabled=0`（停用），不物理删除 |

删除规则：手工人可物理删除；材料人只停用，因为名字来自 `business.md` 或
`tasks.assignee`，删了下次分析还会回来。

零材料也能用：没有 `business.md` 时，页面清单先用代码里扫描到的视图兜底，
门户可以直接新增人员。内置角色始终可用（材料里同名定义优先）：

| key | 名称 | 数据范围 | 边界 |
| --- | --- | --- | --- |
| `member` | 执行人员 | own | 推进本人任务、检索代码 |
| `lead` | 项目负责人 | all | 全部页面与工具 |
| `req_owner` | 需求负责人 | all | 建任务/调计划/查文档，不改代码、不查业务库 |
| `dev_owner` | 开发负责人 | team | 读写代码空间与回滚，业务库只读表结构 |
| `test_owner` | 测试负责人 | all | 只读代码与文档、可改任务状态，不改代码、不查业务库 |
| `analyst` | 数据分析师 | all | 统计口径、只读查询业务库、导出 |
| `viewer` | 客户观察者 | all | 只读进展与打印 |

想要更精确的角色边界，再补业务需求文档。

```bat
wb.cmd people add 钱七 --role member --dept 测试组 --duty "回归与验收"
wb.cmd people set 张三 --model deepseek --llm on
wb.cmd people rules 张三      :: 看该人生效的规则
wb.cmd people disable 李四    :: 停用（材料人只停用）
```

---

## 8. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/people` | 门户页 |
| GET | `/people/print` | 能力矩阵 A4 打印页 |
| GET | `/api/materials` | 三份材料的事实清单（含警告） |
| GET | `/api/people` | 人员列表 + 来源 + 页面 + 角色 + 模型 + 规则数 |
| POST | `/api/people/analyze` | 合并式重建人员模型 |
| POST | `/api/people` | 门户新增人员 |
| PATCH | `/api/people/{id}` | 编辑（角色/部门/职责/范围/模型/开关/启停） |
| DELETE | `/api/people/{id}` | 手工人删除；材料人转停用 |
| GET | `/api/people/{id}/profile` | 档案 + prompt + 生效规则 + 模型状态 |
| GET | `/api/people/{id}/messages` | 该人的对话历史 |
| POST | `/api/people/{id}/chat` | 对话，`use_llm=true/false/null` 控制本次是否用模型 |
| GET | `/api/roles/matrix` | 能力矩阵（含模型与启停状态） |
| GET | `/api/roles/export?fmt=csv\|markdown\|print` | 导出 |
| GET | `/api/models` | 模型列表（掩码）+ 门户开关 |
| POST | `/api/models` | 新增模型 |
| PATCH | `/api/models/{key}` | 编辑（`api_key` 传空表示保留原值） |
| DELETE | `/api/models/{key}` | 删除，并解除人员绑定 |
| POST | `/api/models/{key}/default` | 设为默认 |
| POST | `/api/models/{key}/probe` | 连通性测试（发一次极小请求，会产生少量费用） |
| POST | `/api/models/llm-allowed` | 门户总闸开 / 关 |
| GET | `/api/rules` | 规则列表 + 可选角色 / 人员 |
| POST | `/api/rules` | 新增规则 |
| PATCH | `/api/rules/{id}` | 修改 / 停用 |
| DELETE | `/api/rules/{id}` | 删除 |
| GET | `/api/rules/export` | 导出 Markdown |

---

## 9. 换成你的真实项目（5 步）

> 自动分析只在 `materials/business.md` **存在**时于 Web 启动阶段跑一次；
> 文件不在就保持空表，页面提示还没有人员档案。所以清空后不会自己长回来。

1. 把客户业务需求整理/另存为 `materials/business.md`，按上面的 `|` 格式
   写好 `## 页面` / `## 角色` / `## 人员`（或改 `WORKBENCH_BUSINESS_FILE`）。
2. `.env` 设 `WORKBENCH_CODE_ROOT` 指向真实代码根目录。
3. `.env` 设 `WORKBENCH_EXTERNAL_DB_URL` 连接业务库
   （`sqlite:///...` 或 `postgresql://...`，Postgres 需 `psycopg[binary]`）。
   代码空间与数据库读取沿用已有的路径越界防护、只读 SQL 校验。
4. 运行 `wb.cmd people analyze`（或 POST `/api/people/analyze`）。
5. 打开 `/people`：在「门户设置」里配模型与规则、补人员；
   发现角色颗粒度不对，只改业务需求文档再分析一次即可。

> 若真实业务库里的人员表不叫 `tasks.assignee`：在
> `workbench/materials.py::collect_database()` 里把那条聚合 SQL 换成你的
> 用户/角色表即可，其余链路无需改动。

---

## 10. 验证记录

**2026-11-11（首版）**

- 材料摄取：10 个可用页面、4 类角色、19 个工具、10 张表，0 警告。
- 人员分析：5 人（需求 5 / 数据库 3），每人生成总结、能力卡、能力矩阵。
- 每人 Agent 冒烟：负责人全放行；执行人员「列出待办」自动过滤为本人 1 项
  （隐藏 3 项）、「查数据库」「打开数据库页」「完成他人任务」全部拦截；
  分析师可统计/查表但新建任务被拒；观察者可汇总/导出但进入代码空间被拒。
- 能力矩阵导出 CSV / Markdown / A4 打印页均生成成功。

**2026-11-16（模型与规则配置）**

- `wb.cmd people selftest`：60/60 通过（临时库、离线、不发网络请求）。
  覆盖模型增删改/脱敏/默认解析/Key 回填、规则三层继承与排序、人员增删改停、
  重新分析不丢配置、`_ScopedRegistry` 工具裁剪、`scope=own` 输出过滤、规则降级。
- MySQL 实测：门户新增人员 → 档案/对话/删除全链路正常；
  `scope=own` 对话返回「返回 0 项，已隐藏其他负责人 1 项」。
- API 烟测 25/25：页面、模型、规则、人员、profile、chat 全部通过。
- 既有回归：docs 34/34、code 23/23、run 25/25、trace 34/34；`wb check` 37 工具。

---

## 11. 已知边界

- 权限是**应用层能力边界**，不是登录鉴权：门户本身不校验「当前操作者是谁」，
  选谁就是谁的 Agent。接真实多用户系统时必须补认证与会话绑定。
- 人员身份靠姓名字符串匹配；同名人员需要改成稳定工号。
- 角色与页面从需求文档的简易 DSL 解析，复杂组织层级（部门树、数据行级
  权限、审批链）需要扩展 `roles.py` 的 `data_scope` 规则。
- 模型路径的闸门已接同一套（工具裁剪 + 写前预检 + 读后裁剪），
  但「模型绕过工具、直接从回答里编造数据」只能靠规则与提示词约束，
  不能像工具调用那样硬拦。
- `probe` 会产生极少量费用；不点「测试」就不会发请求。
- 门户只做配置，不做并发控制：两个人同时改同一个人时后写覆盖先写。
