# 业务需求：客户任务工作台（示例材料，可直接替换成你的真实需求文档）

> 这份文件是「材料摄取层」的输入之一。把它换成客户给的真实需求文档即可，
> 只要保留下面 `## 页面` / `## 角色` / `## 人员` 三种段落和 `|` 分隔的行格式，
> 运行 `POST /api/people/analyze` 或 `wb.cmd people analyze` 就会重新推导
> 「每个人能做什么」并为每个人重建专属 Agent。
>
> 另外两份材料不需要写文档：
> - **代码空间**：`WORKBENCH_CODE_ROOT`（默认 `D:/agent`），自动扫描页面路由与工具；
> - **数据库**：内置 `workbench.db` + `WORKBENCH_EXTERNAL_DB_URL`，自动读取表结构与人员字段。

## 1. 业务目标

- 客户用自然语言下达指令，Agent 自动判断意图、调用工具、跳转到对应页面。
- 待办 / 进行中 / 已完成 / 汇总 / 统计 / 导出 / 打印排版形成闭环。
- 每个人只能看到和操作自己职责范围内的页面与数据，所有调用留审计。
- 系统要能从业务需求、代码、数据库里自己说清楚「每个人能做什么」。

## 2. 页面

- todo | 待办 | 查看、新建、领取任务 | create,complete,update,read
- doing | 进行中 | 跟踪正在推进的任务 | read,update,complete
- done | 已完成 | 查看完成说明与耗时 | read
- summary | 汇总 | 按状态分组汇总，可导出 Markdown 或 A4 打印 | read,export,print
- stats | 统计 | 完成率、分布与趋势图表 | read,export
- code | 代码空间 | 向量化检索、精确查找与源码阅读 | read,search
- database | 数据库 | 内置库与可选外部业务库只读查询 | read,query
- audit | 操作审计 | 每次工具调用的能力、参数与结果 | read
- print | 打印页 | 独立 A4 排版，可直接打印 | read,print
- people | 人员 Agent 门户 | 查看每个人的能力矩阵并进入其专属 Agent | read

## 3. 角色

- lead | 项目负责人 | pages=* | tools=* | scope=all | ops=* | 统筹分工、进度、汇总与交付，可进入全部页面、调用全部工具
- req_owner | 需求负责人 | pages=reqs,plan,todo,doing,done,summary,trace,docs,discussion,people,memory | tools=task_list,task_create,task_update,task_complete,task_summary,task_stats,task_export,plan_view,plan_move,doc_toc,doc_section,doc_search,doc_verify,memory_remember,memory_recall,current_time | scope=all | ops=read,create,update,complete,export,memory | 负责需求收集、拆解、优先级与验收口径；可建任务、调计划、查文档，不改代码、不查业务库
- dev_owner | 开发负责人 | pages=today,plan,todo,doing,done,runs,trace,code,docs,discussion,audit,memory,summary | tools=task_list,task_create,task_update,task_complete,task_summary,task_stats,code_search,code_read,code_grep,code_glob,code_outline,code_index,code_write,code_patch,code_mkdir,code_move,code_delete,code_run,code_writes,code_revert,code_spaces,code_space_use,code_space_add,plan_view,plan_move,doc_toc,doc_section,doc_search,doc_index,doc_verify,db_tables,memory_remember,memory_recall,current_time | scope=team | ops=read,create,complete,update,search,index,memory,export | 负责技术方案、代码改动与执行台推进；可读写代码空间并回滚，业务库只看表结构
- test_owner | 测试负责人 | pages=todo,doing,done,summary,stats,trace,code,docs,discussion,audit,memory | tools=task_list,task_update,task_complete,task_summary,task_stats,task_export,code_search,code_read,code_grep,code_glob,code_outline,code_writes,doc_toc,doc_section,doc_search,doc_verify,plan_view,memory_remember,memory_recall,current_time | scope=all | ops=read,update,complete,search,export,memory | 负责验收口径、缺陷登记与回归验证；只读代码与文档、可更新任务状态，不改代码、不查业务库
- member | 执行人员 | pages=todo,doing,done,summary,code,people | tools=task_list,task_create,task_complete,task_update,task_summary,code_*,memory_*,current_time | scope=own | ops=create,complete,update,read,search | 领取并推进分配给自己的任务，检索代码空间辅助实现
- analyst | 数据分析师 | pages=stats,summary,done,database,audit,people | tools=task_list,task_stats,task_summary,task_export,db_*,code_search,code_read,current_time | scope=all | ops=read,export,query | 负责统计口径、只读查询业务库、导出与报表
- viewer | 客户观察者 | pages=done,summary,stats,print,people | tools=task_list,task_summary,task_stats,task_export,current_time | scope=all | ops=read,export,print | 只读查看进展、汇总与打印页，不能改动任何数据

## 4. 人员

- 张三 | lead | 平台组 | 负责整体交付、聊天意图规则与架构决策
- 李四 | member | 后端组 | 负责外部数据库接入、登录与权限模块
- 王五 | member | 前端组 | 负责页面、统计图表与 A4 打印排版
- 赵六 | analyst | 数据组 | 负责统计口径、报表导出与业务库只读查询
- 陈经理 | viewer | 客户方 | 只查看进展汇总与打印件，验收交付

## 5. 术语

- scope=own：查询与统计自动限定为「负责人 = 本人」的数据。
- scope=all：可查看全部数据，但仍受角色 ops 约束，不能越权写操作。
- tools 支持 `*` 与前缀通配（如 `code_*`），最终会与代码里真实注册的工具取交集。
