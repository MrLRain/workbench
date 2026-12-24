"""工具层：openharness 内置工具做实际执行，Workbench 只做包装。

分工：
- 读 / 写 / 改 / 跑命令 / 兜底检索 / 网页抓取，委托 openharness 的
  FileReadTool / FileWriteTool / FileEditTool / GrepTool / GlobTool /
  WebFetchTool / WebSearchTool；
- Workbench 包装层只加四件事：空间边界（safe_path）、改前备份 + 写账本
  （code_writes / run_artifacts）、命令白名单、权限审批（PermissionChecker）。
- 语义检索 / 文档 / 任务 / 数据库 / 记忆等没有 openharness 对应物的能力，
  仍按 BaseTool 契约自实现。
- 不需要空间 / 审计包装的能力（web_fetch / web_search），直接注册原生工具。

工具名与入参保持 code_* 不变，提示词 / 审批解析 / 前端零改动。
每个工具用 Pydantic ``input_model`` 声明入参，``to_api_schema()`` 自动生成
JSON Schema，执行前统一走权限判定，执行后写审计。
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openharness.config.settings import PermissionSettings
from openharness.permissions.checker import PermissionChecker
from openharness.permissions.modes import PermissionMode
from openharness.tools.base import (
    BaseTool,
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
)
from openharness.tools.file_edit_tool import FileEditTool, FileEditToolInput
from openharness.tools.file_read_tool import FileReadTool, FileReadToolInput
from openharness.tools.file_write_tool import FileWriteTool, FileWriteToolInput
from openharness.tools.glob_tool import GlobTool, GlobToolInput
from openharness.tools.grep_tool import GrepTool, GrepToolInput
from openharness.tools.web_fetch_tool import WebFetchTool
from openharness.tools.web_search_tool import WebSearchTool
from pydantic import BaseModel, Field

from workbench import codebase, codewrite, docs, repo, spaces
from workbench.config import settings
from workbench.db import external_db, audit
from workbench.exports import export_tasks

# openharness 内置工具实例（无状态，复用）：实际执行都走它们
_OH_READ = FileReadTool()
_OH_WRITE = FileWriteTool()
_OH_EDIT = FileEditTool()
_OH_GREP = GrepTool()
_OH_GLOB = GlobTool()


def _oh_context(context: ToolExecutionContext, root: Path | str) -> ToolExecutionContext:
    """给内置工具一个限定在空间根目录的执行上下文。"""
    return ToolExecutionContext(
        cwd=Path(root), metadata=getattr(context, "metadata", None) or {}
    )

# 常用写操作在 default 模式下显式放行（仍逐条审计）；readonly 模式下全部拦截。
# 写代码工具放行是为了让模型能真正改代码；风险由空间边界、敏感路径拦截、
# 写前备份 + code_revert、命令白名单 + 无 shell + 超时共同约束。
#
# 拆成两类：
# - _SAFE_WRITES：无副作用或可轻松回滚的写，default 模式下自动放行；
# - _APPROVE_WRITES：改代码 / 删文件 / 跑命令 / 删任务这类「真正动到东西」的写，
#   default 模式下不进 allowed_tools，让 PermissionChecker 返回
#   requires_confirmation=True，交给 QueryEngine 的 permission_prompt 请求人工确认
#   ——「能自主决定的自主决定，不能的请求审批」。
_SAFE_WRITES = (
    "task_create", "task_complete", "task_update",
    "task_export", "code_index", "memory_remember", "doc_index", "plan_move",
    "code_space_use", "code_space_add",
    "group_create", "group_topic", "group_step", "task_run", "task_review",
)
_APPROVE_WRITES = (
    "task_delete",
    "code_write", "code_patch", "code_mkdir", "code_move", "code_delete",
    "code_run", "code_revert",
)


class EmptyInput(BaseModel):
    """无参数工具的输入模型。"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _ok(text: str, **data: Any) -> ToolResult:
    return ToolResult(output=text, is_error=False, metadata={"data": data} if data else {})


def _fail(text: str) -> ToolResult:
    return ToolResult(output=text, is_error=True)


# ---------------------------------------------------------------------------
# run 级检索账本：去重缓存 + 硬预算（仅 run_id>0 生效，聊天交互不受限）
# ---------------------------------------------------------------------------

SEARCH_BUDGET = 8
# 分阶段预算桶：规划/检索子agent/执行各自独立计数，避免规划把执行的口粮吃光；
# 缓存仍按 run 全局共享（同一关键词跨阶段复用不重复花钱）。
SEARCH_STAGE_BUDGETS = {"plan": 8, "search": 6, "exec": 8}
_SEARCH_STAGE = "exec"
_SEARCH_CACHE: dict[int, dict[tuple[int, str], tuple[str, dict[str, Any]]]] = {}
_SEARCH_USED: dict[tuple[int, str], int] = {}


def set_search_stage(stage: str) -> str:
    """切换当前检索预算阶段，返回旧阶段供调用方恢复。"""
    global _SEARCH_STAGE
    old = _SEARCH_STAGE
    _SEARCH_STAGE = stage if stage in SEARCH_STAGE_BUDGETS else "exec"
    return old


def reset_run_search(run_id: int) -> None:
    """清掉一次运行的检索账本（缓存 + 各阶段计数）。"""
    _SEARCH_CACHE.pop(run_id, None)
    for key in [k for k in _SEARCH_USED if k[0] == run_id]:
        _SEARCH_USED.pop(key, None)


def reset_stage_search(run_id: int, stage: str = "exec") -> None:
    """清掉某次运行某阶段的检索计数（缓存保留，重复检索仍命中不计费）。

    执行阶段每条清单都该有独立的检索额度：计数按条重置，缓存跨条共享。
    """
    _SEARCH_USED.pop((int(run_id), stage), None)


def _search_gate(ws_id: int, key: str) -> ToolResult | None:
    """缓存命中回放结果；预算用尽返回收敛指引；否则放行并计一次。"""
    run_id = codewrite.current_run()
    if not run_id:
        return None
    hit = _SEARCH_CACHE.setdefault(run_id, {}).get((ws_id, key))
    if hit is not None:
        text, data = hit
        return _ok("（去重命中：本 run 已用相同参数检索过，结果未变化）\n" + text, **data)
    bucket = (run_id, _SEARCH_STAGE)
    budget = SEARCH_STAGE_BUDGETS.get(_SEARCH_STAGE, SEARCH_BUDGET)
    used = _SEARCH_USED.get(bucket, 0)
    if used >= budget:
        return _ok(
            f"检索预算已用尽（{used}/{budget}，本阶段 code_grep/code_search/code_glob 合计）。"
            "停止检索、基于已有信息收敛：能改的先 write/patch，缺项标「未确认」；"
            "落点文件内容缺失时仍可用 code_read 读目标行段。",
            view="code",
        )
    _SEARCH_USED[bucket] = used + 1
    if len(_SEARCH_CACHE) > 16:
        for old in sorted(_SEARCH_CACHE)[: len(_SEARCH_CACHE) - 16]:
            _SEARCH_CACHE.pop(old, None)
            for key in [k for k in _SEARCH_USED if k[0] == old]:
                _SEARCH_USED.pop(key, None)
    return None


def _search_remember(ws_id: int, key: str, result: ToolResult) -> None:
    run_id = codewrite.current_run()
    if run_id and not result.is_error:
        _SEARCH_CACHE.setdefault(run_id, {})[(ws_id, key)] = (
            result.output, dict(result.metadata.get("data") or {})
        )


def _invalidate_search_cache(ws_id: int) -> None:
    for bucket in _SEARCH_CACHE.values():
        for k in [k for k in bucket if k[0] == ws_id]:
            del bucket[k]


codewrite.WRITE_HOOKS.append(_invalidate_search_cache)


class CachingToolRegistry(ToolRegistry):
    """schema 缓存：model_json_schema 纯函数且贵，注册变化时才重算。"""

    def __init__(self) -> None:
        super().__init__()
        self._schema: list[dict[str, Any]] | None = None

    def register(self, tool: BaseTool) -> None:
        super().register(tool)
        self._schema = None

    def to_api_schema(self) -> list[dict[str, Any]]:
        if self._schema is None:
            self._schema = super().to_api_schema()
        return self._schema


# ---------------------------------------------------------------------------
# 任务工具
# ---------------------------------------------------------------------------


class TaskCreateInput(BaseModel):
    title: str = Field(description="任务标题")
    description: str = Field(default="", description="任务描述")
    priority: str = Field(default="medium", description="low / medium / high / urgent")
    assignee: str = Field(default="", description="负责人")
    tags: list[str] = Field(default_factory=list, description="标签")
    due_date: str = Field(default="", description="截止日期 YYYY-MM-DD")
    req_id: int = Field(default=0, description="所属需求 ID，0 表示不归属")
    est_days: float = Field(default=0.0, description="估算人天")
    plan_date: str = Field(default="", description="计划日 YYYY-MM-DD，空表示未排期")


class TaskCreateTool(BaseTool):
    name = "task_create"
    description = "创建一个待办任务并写入数据库。可带人天、所属需求与计划日。"
    input_model = TaskCreateInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskCreateInput.model_validate(arguments)
        task = repo.create_task(
            title=args.title, description=args.description, priority=args.priority,
            assignee=args.assignee, tags=args.tags, due_date=args.due_date,
            req_id=args.req_id, est_days=args.est_days, plan_date=args.plan_date,
            source="chat",
        )
        extra = f"（{task['est_days']} 人天）" if task["est_days"] else ""
        when = f"，排在 {task['plan_date']}" if task["plan_date"] else ""
        return _ok(f"已创建待办 #{task['id']}：{task['title']}{extra}{when}",
                   task=task, view="todo")


class TaskListInput(BaseModel):
    status: str = Field(default="todo", description="todo / doing / done / archived / open / all")
    query: str = Field(default="", description="标题关键字")
    tag: str = Field(default="", description="标签过滤")
    limit: int = Field(default=100, ge=1, le=1000)


class TaskListTool(BaseTool):
    name = "task_list"
    description = "列出任务，可按状态、关键字、标签过滤。"
    input_model = TaskListInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskListInput.model_validate(arguments)
        status = None if args.status in ("all", "") else args.status
        items = repo.list_tasks(status=status, query=args.query, tag=args.tag, limit=args.limit)
        if not items:
            return _ok("当前没有符合条件的任务。", tasks=[], count=0, view=args.status)
        lines = [
            f"#{i['id']} [{i['status_label']}][{i['priority_label']}] {i['title']}"
            for i in items[:30]
        ]
        return _ok(f"共 {len(items)} 项：\n" + "\n".join(lines), tasks=items, count=len(items), view=args.status)


class TaskCompleteInput(BaseModel):
    task_id: int | None = Field(default=None, description="任务 ID")
    query: str = Field(default="", description="按标题模糊匹配任务（无 ID 时使用）")
    summary: str = Field(default="", description="完成说明 / 汇总")


class TaskCompleteTool(BaseTool):
    name = "task_complete"
    description = "把任务标记为已完成，可写完成汇总。"
    input_model = TaskCompleteInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskCompleteInput.model_validate(arguments)
        target_id = args.task_id
        if target_id is None:
            matches = repo.search_tasks(args.query)
            if not matches:
                return _fail(f"没找到匹配「{args.query}」的任务")
            if len(matches) > 1 and args.query.strip() not in matches[0]["title"].lower():
                preview = "、".join(f"#{i['id']} {i['title']}" for i in matches[:5])
                return _ok(f"匹配到多个任务，请指定 ID：{preview}", candidates=matches[:5])
            target_id = matches[0]["id"]
        task = repo.complete_task(int(target_id), args.summary)
        return _ok(f"已完成 #{task['id']}：{task['title']}", task=task, view="done")


class TaskUpdateInput(BaseModel):
    task_id: int = Field(description="任务 ID")
    title: str | None = None
    description: str | None = None
    status: str | None = None
    priority: str | None = None
    assignee: str | None = None
    tags: list[str] | None = None
    summary: str | None = None


class TaskUpdateTool(BaseTool):
    name = "task_update"
    description = "修改任务字段（状态、优先级、负责人、标签等）。"
    input_model = TaskUpdateInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskUpdateInput.model_validate(arguments)
        fields = {k: v for k, v in args.model_dump().items() if k != "task_id" and v is not None}
        task = repo.update_task(args.task_id, **fields)
        return _ok(f"已更新 #{task['id']}", task=task, view=task["status"])


class TaskDeleteInput(BaseModel):
    task_id: int = Field(description="任务 ID")


class TaskDeleteTool(BaseTool):
    name = "task_delete"
    description = "删除一个任务。"
    input_model = TaskDeleteInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskDeleteInput.model_validate(arguments)
        if not repo.delete_task(args.task_id):
            return _fail(f"任务 {args.task_id} 不存在")
        return _ok(f"已删除 #{args.task_id}", deleted=args.task_id, view="todo")


class TaskSummaryInput(BaseModel):
    days: int | None = Field(default=None, description="只统计最近 N 天，None 表示全部")


class TaskSummaryTool(BaseTool):
    name = "task_summary"
    description = "生成任务汇总（按状态分组，可直接打印）。"
    input_model = TaskSummaryInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskSummaryInput.model_validate(arguments)
        data = repo.build_summary(args.days)
        return _ok(data["text"], summary=data, view="summary")


class TaskStatsInput(BaseModel):
    days: int = Field(default=14, description="趋势天数")


class TaskStatsTool(BaseTool):
    name = "task_stats"
    description = "统计任务数量、完成率、优先级分布与近期完成趋势。"
    input_model = TaskStatsInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskStatsInput.model_validate(arguments)
        data = repo.stats(args.days)
        text = (
            f"共 {data['total']} 项任务，已完成 {data['done']} 项，"
            f"完成率 {data['completion_rate']}%，"
            f"待处理 {data['open']} 项，平均耗时 {data['avg_completion_hours']} 小时。"
        )
        return _ok(text, stats=data, view="stats")


class TaskExportInput(BaseModel):
    format: str = Field(default="csv", description="csv / json / markdown / print")
    status: str = Field(default="all", description="导出范围")
    save: bool = Field(default=True, description="是否写入 exports 目录")


class TaskExportTool(BaseTool):
    name = "task_export"
    description = "把页面上的任务导出为 CSV / JSON / Markdown 或可打印排版页。"
    input_model = TaskExportInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskExportInput.model_validate(arguments)
        result = export_tasks(args.format, args.status, save=args.save)
        return _ok(f"已导出 {args.format.upper()}，共 {result['count']} 项。", export=result, view="export")


# ---------------------------------------------------------------------------
# 代码空间工具
# ---------------------------------------------------------------------------


class CodeSearchInput(BaseModel):
    query: str = Field(description="自然语言或代码符号")
    top_k: int = Field(default=6, ge=1, le=30)
    path_filter: str = Field(default="", description="路径子串过滤")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeSearchTool(BaseTool):
    name = "code_search"
    description = "在已向量化的代码空间里做语义检索，返回文件、行号与片段。"
    input_model = CodeSearchInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeSearchInput.model_validate(arguments)
        ws_id = spaces.space_id(args.space or None)
        key = f"search:{args.query}:{args.top_k}:{args.path_filter}"
        gated = _search_gate(ws_id, key)
        if gated is not None:
            return gated
        hits = codebase.search(args.query, args.top_k, args.path_filter, ws=args.space or None)
        if not hits:
            result = _ok(f"代码空间里没找到与「{args.query}」相关的内容。", hits=[], view="code")
        else:
            # 正文直接进 output：OpenHarness 的 QueryEngine 只把 result.output 回传给模型，
            # metadata.data 里的内容模型看不到。只给路径会让模型再调 code_read 空转。
            blocks = []
            for i, h in enumerate(hits, 1):
                blocks.append(
                    f"[{i}] {h['path']}:{h['start_line']}-{h['end_line']} (score {h['score']})\n"
                    f"{h.get('snippet', '')}"
                )
            result = _ok(f"命中 {len(hits)} 个片段：\n\n" + "\n\n".join(blocks), hits=hits, view="code")
        _search_remember(ws_id, key, result)
        return result


class CodeReadInput(BaseModel):
    path: str = Field(description="相对代码空间根目录的路径")
    start: int = Field(default=1, ge=1)
    end: int = Field(default=0, description="0 表示读到末尾（单次最多 200 行）")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeReadTool(BaseTool):
    name = "code_read"
    description = (
        "读取代码空间内某个文件的内容（带行号，单次最多 200 行），"
        "越界路径会被拒绝。文件较长时用 start 参数分段继续读。"
    )
    input_model = CodeReadInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeReadInput.model_validate(arguments)
        try:
            info = await asyncio.to_thread(codebase.resolve_read, args.path, args.space or None)
        except (FileNotFoundError, ValueError, codebase.PathDenied) as exc:
            return _fail(str(exc))
        path: Path = info["path"]

        def _total() -> int:
            raw = path.read_bytes()
            return raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)

        total = await asyncio.to_thread(_total)
        lo = max(1, int(args.start))
        limit = min(int(args.end) - lo + 1, 200) if int(args.end) > 0 else 200
        limit = max(1, limit)
        result = await _OH_READ.execute(
            FileReadToolInput(path=str(path), offset=lo - 1, limit=limit),
            _oh_context(context, info["root"]),
        )
        if result.is_error:
            return _fail(result.output)
        hi = min(lo + limit - 1, total)
        if result.output.startswith("(no content"):
            content, hi = "", max(0, min(lo - 1, total))
        else:
            content = result.output
        # 正文必须进 output：模型只看到 output 文本，metadata.data 不会回传。
        more = ""
        if hi < total:
            more = f"\n\n[后面还有 {total - hi} 行，可用 start={hi + 1} 继续读]"
        raw_lines = [
            ln.split("\t", 1)[1] if "\t" in ln else ln for ln in content.splitlines()
        ]
        data = {
            "path": info["rel"], "total_lines": total, "start_line": lo, "end_line": hi,
            "content": content, "raw": "\n".join(raw_lines),
            "root": str(info["root"]), "ws_id": info["ws_id"],
        }
        return _ok(
            f"{data['path']} 共 {total} 行，当前显示 {lo}-{hi} 行：\n\n{content}{more}",
            file=data, view="code",
        )


class CodeGrepInput(BaseModel):
    query: str = Field(description="要查找的字面子串")
    limit: int = Field(default=20, ge=1, le=100)
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeGrepTool(BaseTool):
    name = "code_grep"
    description = "在代码空间做精确子串检索（确定性，补充向量检索）。"
    input_model = CodeGrepInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeGrepInput.model_validate(arguments)
        ws_id = spaces.space_id(args.space or None)
        key = f"grep:{args.query}:{args.limit}"
        gated = _search_gate(ws_id, key)
        if gated is not None:
            return gated
        hits = await asyncio.to_thread(codebase.grep, args.query, args.limit, args.space or None)
        if not hits and args.query.strip():
            # 索引没命中（未索引的新文件等）→ openharness GrepTool 磁盘兜底，
            # 字面子串语义用 re.escape 保持与索引检索一致。
            root = spaces.space_root(args.space or None)
            result = await _OH_GREP.execute(
                GrepToolInput(
                    pattern=re.escape(args.query.strip()), root=str(root),
                    case_sensitive=False, limit=args.limit,
                ),
                _oh_context(context, root),
            )
            for line in result.output.splitlines():
                parts = line.split(":", 2)
                if len(parts) == 3 and parts[1].isdigit():
                    rel = parts[0].replace("\\", "/")
                    if rel.startswith("./"):
                        rel = rel[2:]
                    hits.append({"path": rel, "line": int(parts[1]), "text": parts[2]})
        text = "\n".join(f"{h['path']}:{h['line']}  {h['text']}" for h in hits)
        result = _ok(text or "没有命中。", hits=hits, view="code")
        _search_remember(ws_id, key, result)
        return result


class CodeGlobInput(BaseModel):
    pattern: str = Field(default="*", description="路径子串 / 通配符")
    limit: int = Field(default=50, ge=1, le=200)
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeGlobTool(BaseTool):
    name = "code_glob"
    description = "列出代码空间里的文件。"
    input_model = CodeGlobInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeGlobInput.model_validate(arguments)
        ws_id = spaces.space_id(args.space or None)
        key = f"glob:{args.pattern}:{args.limit}"
        gated = _search_gate(ws_id, key)
        if gated is not None:
            return gated
        files = await asyncio.to_thread(
            codebase.glob_files, args.pattern, args.limit, args.space or None
        )
        if not files and (args.pattern or "").strip():
            # 索引没命中 → openharness GlobTool 磁盘兜底（rg  walker 优先，尊重 .gitignore）
            root = spaces.space_root(args.space or None)
            pat = args.pattern.strip()
            if "/" in pat or pat.startswith("**"):
                glob_pat = pat
            elif "*" in pat or "?" in pat:
                glob_pat = f"**/{pat}"
            else:
                glob_pat = f"**/*{pat}*"
            result = await _OH_GLOB.execute(
                GlobToolInput(pattern=glob_pat, root=str(root), limit=args.limit),
                _oh_context(context, root),
            )
            for line in result.output.splitlines():
                if not line or line == "(no matches)":
                    continue
                rel = line.replace("\\", "/")
                if rel.startswith("./"):
                    rel = rel[2:]
                full = root / rel
                files.append({
                    "path": rel,
                    "size": full.stat().st_size if full.is_file() else 0,
                    "ext": Path(rel).suffix.lower(),
                })
        if not files:
            result = _ok("没有匹配的文件。", files=files, view="code")
        else:
            # 只回数量会让模型反复 glob / 猜路径；直接给前 40 条路径。
            shown = files[:40]
            lines = "\n".join(f"- {f['path']}" for f in shown)
            more = f"\n…（共 {len(files)} 个，显示前 {len(shown)} 个）" if len(files) > len(shown) else ""
            result = _ok(f"找到 {len(files)} 个文件：\n{lines}{more}", files=files, view="code")
        _search_remember(ws_id, key, result)
        return result


class CodeIndexInput(BaseModel):
    force: bool = Field(default=False, description="true 强制全量重建")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeIndexTool(BaseTool):
    name = "code_index"
    description = "扫描并向量化代码空间（增量，只处理变化的文件）。"
    input_model = CodeIndexInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeIndexInput.model_validate(arguments)
        result = await asyncio.to_thread(
            codebase.index_codebase, args.force, args.space or None
        )
        text = (
            f"索引完成：新增/更新 {result['indexed_files']} 个文件、"
            f"{result['indexed_chunks']} 个片段，跳过 {result['skipped_files']} 个，"
            f"清理 {result['removed_files']} 个；当前共 {result['status']['files']} 文件 / "
            f"{result['status']['chunks']} 片段，provider={result['provider']}。"
        )
        return _ok(text, index=result, view="code")


class CodeOutlineInput(BaseModel):
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeOutlineTool(BaseTool):
    name = "code_outline"
    description = "代码空间概览：文件数、语言分布、顶层目录分布。"
    input_model = CodeOutlineInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeOutlineInput.model_validate(arguments)
        data = await asyncio.to_thread(codebase.outline, 200, args.space or None)
        return _ok(
            f"代码空间 {data['root']} 共 {data['file_count']} 个可索引文件。",
            outline=data, view="code",
        )


def _run_of(context: ToolExecutionContext) -> int:
    """这次工具调用属于哪次运行：QueryEngine 用 tool_metadata 注入 run_id。

    拿不到就是 0（聊天里直接改文件），链路只记不归属的改动。
    """
    try:
        return int((getattr(context, "metadata", None) or {}).get("run_id") or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# 写代码工具（操作当前代码空间，全部可回滚）
# ---------------------------------------------------------------------------


class CodeWriteInput(BaseModel):
    path: str = Field(description="相对空间根目录的文件路径")
    content: str = Field(description="完整文件内容（UTF-8）")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeWriteTool(BaseTool):
    name = "code_write"
    description = (
        "在代码空间内整文件写入（覆盖已有文件或新建）。写前自动备份，可用 code_revert 回滚。"
        "局部修改优先用 code_patch，避免整文件重写引入无关变更。"
    )
    input_model = CodeWriteInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeWriteInput.model_validate(arguments)
        try:
            prep = await asyncio.to_thread(
                codewrite.prepare_write, args.path, args.content, args.space or None
            )
        except (codewrite.CodeWriteError, FileNotFoundError, PermissionError) as exc:
            return _fail(f"写入失败：{exc}")
        result = await _OH_WRITE.execute(
            FileWriteToolInput(path=str(prep["path"]), content=args.content),
            _oh_context(context, prep["root"]),
        )
        if result.is_error:
            return _fail(f"写入失败：{result.output}")
        data = await asyncio.to_thread(
            functools.partial(codewrite.finish_write, prep, run_id=_run_of(context))
        )
        verb = "新建" if data["created"] else "覆盖"
        return _ok(
            f"已{verb} {data['path']}（{data['lines']} 行，{data['bytes']} 字节；"
            f"写入 #{data['id']}，可 code_revert 回滚）",
            write=data, view="code",
        )


class CodePatchInput(BaseModel):
    path: str = Field(description="相对空间根目录的文件路径")
    old: str = Field(description="要替换的原文片段（含缩进，必须唯一匹配）")
    new: str = Field(description="替换后的内容；空串表示删除这段")
    replace_all: bool = Field(default=False, description="true 替换全部匹配")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodePatchTool(BaseTool):
    name = "code_patch"
    description = (
        "在文件里做精确子串替换，适合局部改代码。old 必须能唯一匹配（含缩进）；"
        "匹配不到或多处匹配都会拒绝，不会猜位置。改完自动更新索引。"
    )
    input_model = CodePatchInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodePatchInput.model_validate(arguments)
        try:
            prep = await asyncio.to_thread(
                functools.partial(
                    codewrite.prepare_patch, args.path, args.old, args.new,
                    ws=args.space or None, replace_all=args.replace_all,
                )
            )
        except (codewrite.CodeWriteError, FileNotFoundError, PermissionError) as exc:
            return _fail(f"修改失败：{exc}")
        result = await _OH_EDIT.execute(
            FileEditToolInput(
                path=str(prep["path"]), old_str=args.old, new_str=args.new,
                replace_all=args.replace_all,
            ),
            _oh_context(context, prep["root"]),
        )
        if result.is_error:
            return _fail(f"修改失败：{result.output}")
        data = await asyncio.to_thread(
            functools.partial(codewrite.finish_patch, prep, run_id=_run_of(context))
        )
        return _ok(
            f"已修改 {data['path']}，替换 {data['replacements']} 处（写入 #{data['id']}）",
            write=data, view="code",
        )


class CodeMkdirInput(BaseModel):
    path: str = Field(description="相对空间根目录的目录路径")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeMkdirTool(BaseTool):
    name = "code_mkdir"
    description = "在代码空间内创建目录（含父目录）。"
    input_model = CodeMkdirInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeMkdirInput.model_validate(arguments)
        try:
            data = await asyncio.to_thread(
                functools.partial(
                    codewrite.make_dir, args.path, args.space or None,
                    run_id=_run_of(context),
                )
            )
        except (codewrite.CodeWriteError, PermissionError) as exc:
            return _fail(f"创建目录失败：{exc}")
        return _ok(f"目录已就绪：{data['path']}", mkdir=data, view="code")


class CodeMoveInput(BaseModel):
    src: str = Field(description="源路径（相对空间根目录）")
    dst: str = Field(description="目标路径（相对空间根目录）")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeMoveTool(BaseTool):
    name = "code_move"
    description = "移动或重命名文件 / 目录；目标已存在时拒绝。目录移动后建议 code_index 重建索引。"
    input_model = CodeMoveInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeMoveInput.model_validate(arguments)
        try:
            data = await asyncio.to_thread(
                functools.partial(
                    codewrite.move_path, args.src, args.dst, ws=args.space or None,
                    run_id=_run_of(context),
                )
            )
        except (codewrite.CodeWriteError, FileNotFoundError, PermissionError) as exc:
            return _fail(f"移动失败：{exc}")
        return _ok(f"已移动 {data['src']} → {data['dst']}", move=data, view="code")


class CodeDeleteInput(BaseModel):
    path: str = Field(description="相对空间根目录的文件或目录路径")
    recursive: bool = Field(default=False, description="true 才允许删非空目录")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeDeleteTool(BaseTool):
    name = "code_delete"
    description = (
        "删除文件或目录。文件会先备份到回收区，可用 code_revert 恢复；"
        "非空目录必须显式 recursive=true。"
    )
    input_model = CodeDeleteInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeDeleteInput.model_validate(arguments)
        try:
            data = await asyncio.to_thread(
                functools.partial(
                    codewrite.delete_path, args.path,
                    ws=args.space or None, recursive=args.recursive,
                    run_id=_run_of(context),
                )
            )
        except (codewrite.CodeWriteError, FileNotFoundError, PermissionError) as exc:
            return _fail(f"删除失败：{exc}")
        return _ok(
            f"已删除{data['kind']} {data['path']}（备份：{'有' if data['backup'] else '无'}）",
            delete=data, view="code",
        )


class CodeRunInput(BaseModel):
    command: str = Field(
        description=(
            "白名单命令，如 python -m compileall -q . / python -m pytest -q / npm test；"
            "Java 模块验证写 `cd lims/lims-job-service && mvn -q compile -DskipTests`；"
            "只有仓库根目录有聚合 pom.xml 时才可用 -pl <模块> -am；公共模块改完先 mvn -q install -DskipTests"
        )
    )
    timeout: int = Field(default=60, ge=5, le=300, description="超时秒数")
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeRunTool(BaseTool):
    name = "code_run"
    description = (
        "在空间根目录执行白名单内的验证命令（编译 / 测试 / 类型检查），无 shell、带超时、输出截断。"
        "用于改完代码后验证；不允许 rm / git / 任意脚本。"
    )
    input_model = CodeRunInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeRunInput.model_validate(arguments)
        try:
            result = await asyncio.to_thread(codewrite.run_command, args.command, args.space or None,
                                             args.timeout, run_id=_run_of(context) or codewrite.current_run())
        except (OSError, ValueError, RuntimeError, codewrite.CodeWriteError) as exc:
            return _fail(str(exc))
        body = (result["stdout"] + "\n" + result["stderr"]).strip()
        label = "复用已通过的结果" if result["cached"] else f"exit {result['returncode']}"
        return ToolResult(output=f"{result['command']} · {label}\n{body[-3000:]}",
                          is_error=not result["ok"], metadata={"data": {"run": result, "view": "code"}})


class TerminalInput(BaseModel):
    reason: str = Field(default="", max_length=240, description="向用户说明为何需要此命令")
    argv: list[str] = Field(min_length=1, max_length=100, description="程序和参数，逐项传递")
    cwd: str = "."
    timeout: int = Field(default=60, ge=1, le=300)


class TerminalTool(BaseTool):
    name = "project_terminal"
    description = "人工批准后在断网临时副本执行自定义命令。每次副本独立，修改不回写。"
    input_model = TerminalInput

    async def execute(self, arguments, context):
        from workbench import isolation
        args = TerminalInput.model_validate(arguments)
        rid = _run_of(context)
        try:
            root = spaces.space_root()
            cwd = codebase.safe_path(args.cwd)
            proc = await asyncio.to_thread(isolation.execute, root, cwd, args.argv, args.timeout, rid)
            codewrite.record_command(None, f"隔离终端 {args.argv[0]} → exit {proc.returncode}", run_id=rid)
            return ToolResult(output=f"exit {proc.returncode}\n" + (proc.stdout + proc.stderr)[-4000:],
                              is_error=proc.returncode != 0)
        except Exception as exc:
            return _fail(str(exc))


class DecisionOption(BaseModel):
    label: str = Field(description="方案名称，一句话说清做什么")
    hint: str = Field(default="", description="该方案的思路 / 影响面 / 代价")


class PlanDecisionInput(BaseModel):
    question: str = Field(description="需要人工决策的方案级问题")
    options: list[DecisionOption] = Field(
        min_length=2, max_length=4, description="2–4 个候选方案，把你推荐的放第一个"
    )


class PlanDecisionTool(BaseTool):
    name = "plan_decision"
    description = (
        "让人工在多个方案之间做选择：只用于方案级取舍（实现路线、口径冲突、影响面大的选择），"
        "技术细节自己决定不要问。挂决策卡等人工选择并返回所选方案；超时则按推荐方案继续。"
    )
    input_model = PlanDecisionInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = PlanDecisionInput.model_validate(arguments)
        rid = _run_of(context) or codewrite.current_run()
        if not rid:
            return _fail("plan_decision 只在执行台运行中可用；普通对话请直接把方案列给用户。")
        from workbench import runner

        try:
            result = await runner.request_decision(
                rid, args.question, [o.model_dump() for o in args.options]
            )
        except runner.RunError as exc:
            return _fail(str(exc))
        if result.get("timeout"):
            return _ok(
                "人工未在限时内决策：按你推荐的方案（第一个选项）继续，并在总结中注明未经人工确认。",
                decision={"timeout": True},
            )
        opt = result.get("option") or {}
        who = "决策模型" if result.get("by") == "decision" else "人工"
        return _ok(
            f"{who}已选择：{opt.get('label')}"
            + (f"（{opt.get('hint')}）" if opt.get("hint") else "")
            + "。按此方案继续。",
            decision=opt,
        )


class CodeWritesInput(BaseModel):
    limit: int = Field(default=15, ge=1, le=100)
    space: str = Field(default="", description="空间名称或 ID；空表示当前空间")


class CodeWritesTool(BaseTool):
    name = "code_writes"
    description = "查看当前空间的写操作记录（写 / 改 / 删 / 移动 / 命令），带可回滚标记。"
    input_model = CodeWritesInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeWritesInput.model_validate(arguments)
        rows = await asyncio.to_thread(
            codewrite.list_writes, args.limit, args.space or None
        )
        if not rows:
            return _ok("当前空间还没有写操作记录。", writes=[], view="code")
        lines = [
            f"#{r['id']} {r['ts'][:19]} {r['op']} {r['path'] or '-'}"
            + ("（可回滚）" if r["can_revert"] else "")
            for r in rows
        ]
        return _ok("最近写操作：\n" + "\n".join(lines), writes=rows, view="code")


class CodeRevertInput(BaseModel):
    write_id: int = Field(description="code_writes / code_write 返回的写入 ID")


class CodeRevertTool(BaseTool):
    name = "code_revert"
    description = "按写入 ID 回滚一次写 / 改 / 删 / 移动操作，并把文件索引同步回去。"
    input_model = CodeRevertInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeRevertInput.model_validate(arguments)
        try:
            data = await asyncio.to_thread(codewrite.revert, args.write_id)
        except (codewrite.CodeWriteError, FileNotFoundError) as exc:
            return _fail(f"回滚失败：{exc}")
        return _ok(
            f"已回滚 #{data['reverted']}：{data['path']}（{data['action']}）",
            revert=data, view="code",
        )


class CodeSpacesTool(BaseTool):
    name = "code_spaces"
    description = "列出全部代码空间、当前激活空间与各自的文件 / 片段数。"
    input_model = EmptyInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        rows = await asyncio.to_thread(spaces.list_spaces)
        active = next((r for r in rows if r["active"]), None)
        lines = [
            f"{'●' if r['active'] else '○'} #{r['id']} {r['name']}  {r['root']}"
            f"  {r['files']} 文件 / {r['chunks']} 片段"
            + ("" if r["exists"] else "  [目录不存在]")
            for r in rows
        ]
        head = f"当前空间：{active['name']}（{active['root']}）" if active else "没有空间"
        return _ok(head + "\n" + "\n".join(lines), spaces=rows, active=active)


class CodeSpaceUseInput(BaseModel):
    space: str = Field(description="空间名称或 ID")


class CodeSpaceUseTool(BaseTool):
    name = "code_space_use"
    description = "切换当前代码空间。之后的检索、读写、命令都在新空间里执行。"
    input_model = CodeSpaceUseInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeSpaceUseInput.model_validate(arguments)
        try:
            data = await asyncio.to_thread(spaces.activate_space, args.space)
        except spaces.SpaceError as exc:
            return _fail(str(exc))
        return _ok(
            f"已切换到空间「{data['name']}」：{data['root']}"
            f"（{data['files']} 文件 / {data['chunks']} 片段）",
            space=data, view="code",
        )


class CodeSpaceAddInput(BaseModel):
    name: str = Field(default="", description="空间名称；空则用目录名")
    root: str = Field(description="目录绝对路径（也接受相对项目根的路径）")
    kind: str = Field(default="repo", description="repo / dir / docs")
    note: str = Field(default="", description="备注")
    activate: bool = Field(default=True, description="注册后是否立即切换过去")


class CodeSpaceAddTool(BaseTool):
    name = "code_space_add"
    description = "把一个已存在的目录注册成新的代码空间，可选立即激活。"
    input_model = CodeSpaceAddInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = CodeSpaceAddInput.model_validate(arguments)
        try:
            data = await asyncio.to_thread(
                functools.partial(
                    spaces.create_space, args.name, args.root,
                    kind=args.kind, note=args.note, activate=args.activate,
                )
            )
        except spaces.SpaceError as exc:
            return _fail(f"注册空间失败：{exc}")
        return _ok(
            f"已注册空间「{data['name']}」：{data['root']}"
            + ("，并已切换过去" if data["active"] else ""),
            space=data, view="code",
        )


# ---------------------------------------------------------------------------
# 数据库工具
# ---------------------------------------------------------------------------


class DbQueryInput(BaseModel):
    sql: str = Field(description="单条只读 SELECT / WITH 语句")
    limit: int = Field(default=50, ge=1, le=500)


class DbQueryTool(BaseTool):
    name = "db_query"
    description = "在配置的外部数据库上执行只读查询（写操作与多语句一律拒绝）。"
    input_model = DbQueryInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = DbQueryInput.model_validate(arguments)
        rows = await asyncio.to_thread(external_db.query, args.sql, args.limit)
        source = "external" if external_db.configured else "builtin"
        label = "外部数据库" if source == "external" else "内置工作台库"
        return _ok(f"从{label}返回 {len(rows)} 行", rows=rows, sql=args.sql,
                   source=source, view="database")


class DbTablesTool(BaseTool):
    name = "db_tables"
    description = "列出外部数据库里的表。"
    input_model = EmptyInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        tables = await asyncio.to_thread(external_db.tables)
        configured = external_db.configured
        prefix = "外部数据库" if configured else "未配置外部库，当前为内置工作台库"
        return _ok(f"{prefix}，共 {len(tables)} 张表：{', '.join(tables[:30])}",
                   tables=tables, configured=configured,
                   source="external" if configured else "builtin", view="database")


# ---------------------------------------------------------------------------
# 长期记忆（OpenHarness memory 子系统）
# ---------------------------------------------------------------------------


class MemoryRememberInput(BaseModel):
    title: str = Field(description="记忆标题")
    content: str = Field(description="要长期记住的内容")


class MemoryRememberTool(BaseTool):
    name = "memory_remember"
    description = "把一条事实写入 OpenHarness 跨会话记忆（项目 MEMORY.md 体系）。"
    input_model = MemoryRememberInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        from openharness.memory.manager import add_memory_entry

        args = MemoryRememberInput.model_validate(arguments)
        try:
            path = await asyncio.to_thread(
                add_memory_entry, str(settings.code_root), args.title, args.content
            )
            return _ok(f"已记住：{args.title}（{path}）", path=str(path), view="memory")
        except Exception as exc:
            return _fail(f"写入记忆失败：{type(exc).__name__}: {exc}")


class MemoryRecallInput(BaseModel):
    query: str = Field(description="检索关键词")
    max_results: int = Field(default=5, ge=1, le=20)


class MemoryRecallTool(BaseTool):
    name = "memory_recall"
    description = "检索 OpenHarness 跨会话长期记忆。"
    input_model = MemoryRecallInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        from openharness.memory.search import find_relevant_memories

        args = MemoryRecallInput.model_validate(arguments)
        try:
            hits = await asyncio.to_thread(
                find_relevant_memories, args.query, str(settings.code_root),
                max_results=args.max_results,
            )
            items = [
                {"title": getattr(h, "title", ""), "path": str(getattr(h, "path", "")),
                 "content": str(getattr(h, "content", ""))[:500]}
                for h in hits
            ]
            return _ok(f"命中 {len(items)} 条记忆", memories=items, view="memory")
        except Exception as exc:
            return _fail(f"检索记忆失败：{type(exc).__name__}: {exc}")


class CurrentTimeTool(BaseTool):
    name = "current_time"
    description = "返回当前时间（ISO 8601）。"
    input_model = EmptyInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        return _ok(datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   now=datetime.now(timezone.utc).isoformat(timespec="seconds"))


# ---------------------------------------------------------------------------
# 群讨论遥控（IM / 聊天下活）：开群、发话题、推进、执行、验收
# ---------------------------------------------------------------------------


class GroupCreateInput(BaseModel):
    topic: str = Field(default="", description="讨论话题，可留空")
    members: list[str] = Field(default_factory=list, description="成员名单（人名），留空自动选默认成员")
    max_rounds: int = Field(default=0, description="轮次上限，0 表示无限聊")


class GroupCreateTool(BaseTool):
    name = "group_create"
    description = "开一个群讨论（可从微信/飞书直接下指令）。成员给人名，留空自动选默认成员，默认无限聊。"
    input_model = GroupCreateInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        from workbench import discussion, roles

        args = GroupCreateInput.model_validate(arguments)
        names = [n.strip() for n in (args.members or []) if n.strip()]
        people = roles.list_people()
        by_name = {p["name"]: p["id"] for p in people}
        pids = [by_name[n] for n in names if n in by_name]
        missing = [n for n in names if n not in by_name]
        # 被 @ 的 / 指定的成员放前面；不足 2 人时用可用人员补足，保证 @ 的人不丢
        auto_filled: list[str] = []
        if len(pids) < 2:
            for p in people[:4]:
                if p["id"] not in pids:
                    pids.append(p["id"])
                    auto_filled.append(p["name"])
                if len(pids) >= 2:
                    break
        if not pids:
            return _fail("群讨论至少需要 2 位成员，请先在人员 Agent 门户分析材料或指定成员名单")
        group = discussion.create_group({
            "topic": args.topic, "members": pids, "host_pid": pids[0],
            "mode": "round_robin", "max_rounds": args.max_rounds, "unlimited": args.max_rounds <= 0,
        })
        member_names = ", ".join(n for n in names if n in by_name) or "（自动选择）"
        hint = ""
        if auto_filled:
            hint += f"；自动补足：{'、'.join(auto_filled)}"
        if missing:
            hint += f"；未识别的成员：{'、'.join(missing)}"
        return _ok(
            f"已开群 #{group['id']}「{group['topic']}」（成员：{member_names}{hint}，无限聊模式）。"
            "发送「群 话题：<内容>」给群里发话题，或「推进群」推进一轮。",
            group=group,
        )


class GroupTopicInput(BaseModel):
    gid: int = Field(default=0, description="群 ID，0 表示最近的 open 群")
    content: str = Field(description="话题内容")


class GroupTopicTool(BaseTool):
    name = "group_topic"
    description = "给群讨论发话题（更新群话题，Agent 下一轮按新话题讨论）。"
    input_model = GroupTopicInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        import re

        from workbench import discussion, roles

        args = GroupTopicInput.model_validate(arguments)
        gid = int(args.gid or 0)
        if gid <= 0:
            group = discussion.latest_open_group()
            if group is None:
                return _fail("当前没有进行中的群讨论，先发送「开群：话题」")
            gid = int(group["id"])
        # 解析「（点名：张三、李四）」→ pinned person_id（来自网页 @ 或飞书 @）
        content = args.content
        pinned: list[str] = []
        pin_m = re.search(r"[（(]点名[:：]\s*([^）)]+)[）)]", content)
        if pin_m:
            content = content[:pin_m.start()] + content[pin_m.end():]
            by_name = {p["name"]: p["id"] for p in roles.list_people()}
            for token in re.split(r"[、,，/和\s]+", pin_m.group(1)):
                token = token.strip()
                if not token:
                    continue
                pid = by_name.get(token)
                if pid is None:
                    hit = roles.find_by_name(token)
                    pid = hit["id"] if hit else ""
                if pid:
                    pinned.append(pid)
            pinned = list(dict.fromkeys(pinned))
        try:
            item = discussion.post_topic(gid, content.strip(), pinned=pinned or None)
        except KeyError:
            return _fail(f"群 #{gid} 不存在")
        pin_note = f"（已点名：本轮只让这 {len(pinned)} 人发言）" if pinned else ""
        return _ok(f"已把话题发到群 #{gid}：「{content[:80]}」{pin_note}。发送「推进群」开始讨论。", message=item)


class GroupStepInput(BaseModel):
    gid: int = Field(default=0, description="群 ID，0 表示最近的 open 群")
    focus: str = Field(default="", description="本轮特别要求")


class GroupStepTool(BaseTool):
    name = "group_step"
    description = "推进群讨论一轮（后台执行，完成后总结会自动推送到微信/飞书）。"
    input_model = GroupStepInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        import threading

        from workbench import discussion

        args = GroupStepInput.model_validate(arguments)
        gid = int(args.gid or 0)
        if gid <= 0:
            group = discussion.latest_open_group()
            if group is None:
                return _fail("当前没有进行中的群讨论，先发送「开群：话题」")
            gid = int(group["id"])
        focus = str(args.focus or "")[:500]

        def _run_bg() -> None:
            # IM 场景事件循环随回复结束而关闭，必须独立线程自起 loop；
            # 讨论总结完成后由 dispatch.discussion 推送到微信/飞书
            try:
                asyncio.run(discussion.run_round(int(gid), focus=focus))
            except Exception as exc:
                print(f"[workbench] IM 推进群 #{gid} 失败：{type(exc).__name__}: {exc}", flush=True)

        threading.Thread(target=_run_bg, name=f"wb-im-round-{gid}", daemon=True).start()
        return _ok(f"群 #{gid} 已开始推进一轮（后台执行）。讨论总结完成后会推送到微信/飞书。")


class TaskRunInput(BaseModel):
    task_id: int = Field(default=0, description="任务 ID，0 表示按标题匹配")
    query: str = Field(default="", description="任务标题关键字（无 ID 时使用）")
    mode: str = Field(default="auto", description="执行模式：auto / dry / live")


class TaskRunTool(BaseTool):
    name = "task_run"
    description = "发起任务执行（后台运行，执行完成后交付摘要推送到微信/飞书并自动提交验收）。"
    input_model = TaskRunInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        from workbench import runner

        args = TaskRunInput.model_validate(arguments)
        target_id = int(args.task_id or 0)
        if target_id <= 0 and args.query:
            matches = repo.search_tasks(args.query)
            if not matches:
                return _fail(f"没找到匹配「{args.query}」的任务")
            if len(matches) > 1:
                preview = "、".join(f"#{i['id']} {i['title']}" for i in matches[:5])
                return _ok(f"匹配到多个任务，请指定 ID：{preview}", candidates=matches[:5])
            target_id = int(matches[0]["id"])
        elif target_id <= 0:
            matches = repo.list_tasks(status="todo", limit=1)
            if not matches:
                return _fail("没有待办任务可执行")
            target_id = int(matches[0]["id"])
        try:
            run = await asyncio.to_thread(runner.start, target_id, args.mode or "auto")
        except Exception as exc:
            return _fail(f"发起执行失败：{type(exc).__name__}: {exc}")
        return _ok(
            f"任务 #{target_id} 已发起执行（运行 #{run.get('id')}，模式 {run.get('mode_label')}）。"
            "执行完成后交付摘要会推送到微信/飞书，任务自动提交验收。",
            run={"id": run.get("id"), "status": run.get("status")},
        )


class TaskReviewInput(BaseModel):
    action: str = Field(default="submit", description="submit / accept / reject")
    task_id: int = Field(default=0, description="任务 ID，0 表示按标题匹配")
    query: str = Field(default="", description="任务标题关键字（无 ID 时使用）")
    note: str = Field(default="", description="验收说明 / 打回意见")


class TaskReviewTool(BaseTool):
    name = "task_review"
    description = "验收操作：action=submit 提交验收 / accept 验收通过 / reject 验收打回（打回必须写意见）。"
    input_model = TaskReviewInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = TaskReviewInput.model_validate(arguments)
        action = str(args.action or "submit").strip().lower()
        target_id = int(args.task_id or 0)
        if target_id <= 0 and args.query:
            matches = repo.search_tasks(args.query)
            if not matches:
                return _fail(f"没找到匹配「{args.query}」的任务")
            target_id = int(matches[0]["id"])
        if target_id <= 0:
            return _fail("请指定任务 ID 或标题关键字")
        note = str(args.note or "").strip()
        if action == "reject" and not note:
            return _fail("打回时必须写验收意见")
        try:
            if action == "submit":
                task = repo.submit_review(target_id, note)
                text = f"任务 #{target_id} 已提交验收（{task['status_label']}），等待验收结论"
            elif action == "accept":
                task = repo.accept_review(target_id)
                text = f"任务 #{target_id} 验收通过，已完成"
            elif action == "reject":
                task = repo.reject_review(target_id, note)
                text = f"任务 #{target_id} 验收打回，已回到「{task['status_label']}」，按意见修改后重新提交"
            else:
                return _fail("action 只能是 submit / accept / reject")
        except KeyError:
            return _fail(f"任务 #{target_id} 不存在")
        except ValueError as exc:
            return _fail(str(exc))
        # 验收结论回帖到关联群 + 分发到 IM
        try:
            from workbench import discussion as _disc
            from workbench import dispatch as _disp

            await asyncio.to_thread(_disc.post_review_back, target_id, action, task)
            await asyncio.to_thread(_disp.review_change, action, task)
        except Exception:
            pass
        return _ok(text, task=task)


# ---------------------------------------------------------------------------
# 文档空间（D 线：目录 → 取节 → 检索，替代整篇读入）
# ---------------------------------------------------------------------------


class DocTocInput(BaseModel):
    doc: str = Field(description="文档路径，相对文档根目录")
    max_entries: int = Field(default=80, ge=1, le=400, description="最多显示多少节")
    space: str = Field(default="", description="空间名称或 ID，留空用当前工作空间")


class DocTocTool(BaseTool):
    name = "doc_toc"
    description = "查看文档目录：章节层级、每节 token 数与行号。读长文档前先调这个，不要整篇读。"
    input_model = DocTocInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = DocTocInput.model_validate(arguments)
        try:
            result = await asyncio.to_thread(
                docs.toc, args.doc, args.max_entries, ws=args.space or None
            )
        except Exception as exc:
            return _fail(f"读取目录失败：{type(exc).__name__}: {exc}")
        return _ok(docs.render_toc(result), toc=result, view="docs")


class DocSectionInput(BaseModel):
    doc: str = Field(description="文档路径")
    heading: str = Field(default="", description="标题文字（可只写关键字）；留空取文档开头")
    budget: int = Field(default=0, ge=0, le=20000, description="返回的 token 上限，0 用默认值")
    include_children: bool = Field(default=True, description="是否包含子节")
    space: str = Field(default="", description="空间名称或 ID，留空用当前工作空间")


class DocSectionTool(BaseTool):
    name = "doc_section"
    description = "按标题读取文档的一节（默认含子节），按 token 预算截断。替代整篇读取。"
    input_model = DocSectionInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = DocSectionInput.model_validate(arguments)
        try:
            result = await asyncio.to_thread(
                docs.section, args.doc, args.heading, args.budget,
                args.include_children, ws=args.space or None,
            )
        except Exception as exc:
            return _fail(f"读取章节失败：{type(exc).__name__}: {exc}")
        return _ok(docs.render_section(result), section=result, view="docs")


class DocSearchInput(BaseModel):
    query: str = Field(description="检索关键词或自然语言问题")
    k: int = Field(default=5, ge=1, le=20, description="返回条数")
    budget: int = Field(default=1200, ge=200, le=8000, description="片段总 token 预算")
    doc: str = Field(default="", description="限定在某篇文档内检索，留空为全部")
    space: str = Field(default="", description="空间名称或 ID，留空用当前工作空间")


class DocSearchTool(BaseTool):
    name = "doc_search"
    description = "在文档库中检索（BM25 + 标题加权），返回命中章节与片段，用于定位该读哪一节。"
    input_model = DocSearchInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = DocSearchInput.model_validate(arguments)
        try:
            hits = await asyncio.to_thread(
                docs.search, args.query, args.k, args.budget, args.doc,
                ws=args.space or None,
            )
        except Exception as exc:
            return _fail(f"检索文档失败：{type(exc).__name__}: {exc}")
        return _ok(docs.render_search(hits), hits=hits, view="docs")


class DocIndexInput(BaseModel):
    force: bool = Field(default=False, description="强制全量重建索引")
    space: str = Field(default="", description="空间名称或 ID，留空用当前工作空间")


class DocIndexTool(BaseTool):
    name = "doc_index"
    description = "为文档库建立/更新标题级索引（增量）。新文档加入后需要先跑一次。"
    input_model = DocIndexInput
    capability = "write"

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = DocIndexInput.model_validate(arguments)
        try:
            result = await asyncio.to_thread(
                docs.index_docs, args.force, ws=args.space or None
            )
        except Exception as exc:
            return _fail(f"建立文档索引失败：{type(exc).__name__}: {exc}")
        head = (
            f"文档索引完成（{result.get('space','')}）：{result['indexed_files']} 篇 / "
            f"{result['indexed_chunks']} 节（跳过 {result['skipped_files']} 篇未变，"
            f"清理 {result['removed_files']} 篇已删）"
        )
        if result.get("unsupported_count"):
            head += f"，{result['unsupported_count']} 个文件格式暂不支持"
        return _ok(head, **result, view="docs")


class DocVerifyInput(BaseModel):
    doc: str = Field(default="", description="只校验某篇文档，留空校验全部")
    space: str = Field(default="", description="空间名称或 ID，留空用当前工作空间")


class DocVerifyTool(BaseTool):
    name = "doc_verify"
    description = "校验文档中的 path:line 引用是否仍然成立（文件存在、行号未越界）。"
    input_model = DocVerifyInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = DocVerifyInput.model_validate(arguments)
        try:
            result = await asyncio.to_thread(
                docs.verify_refs, args.doc, ws=args.space or None
            )
        except Exception as exc:
            return _fail(f"校验引用失败：{type(exc).__name__}: {exc}")
        if not result["checked"]:
            return _ok("没有发现 path:line 形式的引用。", **result, view="docs")
        head = (
            f"引用校验：{result['checked']} 条，正常 {result['ok']}，"
            f"文件缺失 {result['missing']}，行号越界 {result['out_of_range']}，"
            f"裸文件名歧义 {result['ambiguous']}"
        )
        return _ok(head, **result, view="docs")


# ---------------------------------------------------------------------------
# 个人工作流：看计划 / 调计划
# ---------------------------------------------------------------------------


class PlanViewInput(BaseModel):
    day: str = Field(default="", description="日期 YYYY-MM-DD；留空表示今天")
    week: bool = Field(default=False, description="true 看本周七天负载，false 看单天")


def _req_names() -> dict[int, str]:
    try:
        return {r["id"]: r["title"] for r in repo.list_requirements(limit=200)}
    except Exception:
        return {}


def _render_day_plan(plan: dict[str, Any]) -> str:
    names = _req_names()
    head = (
        f"{plan['day']} · {plan['total']} 项 · 待投入 {plan['est_days']} 人天"
        f"（已完成 {plan['done']}）"
    )
    if not plan["tasks"]:
        return head + "\n（这天还没排活。可以用「把 XX 排到明天」安排）"
    lines = [head]
    for task in plan["tasks"]:
        mark = "✔" if task["status"] == "done" else "·"
        req = names.get(task["req_id"], "") if task["req_id"] else ""
        tail = f"　{req}" if req else ""
        days = f"　{task['est_days']}d" if task["est_days"] else ""
        lines.append(f"{mark} #{task['id']} {task['title']}{days}{tail}")
    return "\n".join(lines)


class PlanViewTool(BaseTool):
    name = "plan_view"
    description = "查看计划：某天要做的任务与人天合计，或本周七天的负载分布。回答「今天做什么」用这个。"
    input_model = PlanViewInput
    capability = "read"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return True

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = PlanViewInput.model_validate(arguments)
        try:
            if args.week:
                week = await asyncio.to_thread(repo.week_plan, args.day)
                lines = [
                    f"{week['start']} ~ {week['end']} · 本周合计 {week['total_days']} 人天",
                ]
                for day in week["days"]:
                    titles = "、".join(t["title"] for t in day["tasks"]) or "—"
                    flag = "（今天）" if day["is_today"] else ""
                    lines.append(
                        f"周{day['weekday']} {day['day'][5:]}{flag}　{day['est_days']}d　{titles}"
                    )
                if week["unscheduled"]:
                    lines.append(f"未排期 {len(week['unscheduled'])} 项")
                return _ok("\n".join(lines), week=week, view="plan")
            plan = await asyncio.to_thread(repo.day_plan, args.day)
        except Exception as exc:
            return _fail(f"读取计划失败：{type(exc).__name__}: {exc}")
        return _ok(_render_day_plan(plan), plan=plan, view="today")


class PlanMoveInput(BaseModel):
    target: str = Field(description="任务标题关键字，或 #任务ID")
    day: str = Field(default="", description="目标日期 YYYY-MM-DD；空串表示移出计划")


class PlanMoveTool(BaseTool):
    name = "plan_move"
    description = "把某个任务排到指定日期（或移出计划）。改计划用这个，不要直接改数据库。"
    input_model = PlanMoveInput
    capability = "write"

    def is_read_only(self, arguments: BaseModel) -> bool:
        return False

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext) -> ToolResult:
        args = PlanMoveInput.model_validate(arguments)
        raw = (args.target or "").strip()
        if not raw:
            return _fail("要说明是哪个任务，可以写标题关键字或 #ID")
        task_id = 0
        if raw.startswith("#") and raw[1:].strip().isdigit():
            task_id = int(raw[1:].strip())
        else:
            hits = await asyncio.to_thread(repo.search_tasks, raw)
            if not hits:
                return _fail(f"没找到匹配「{raw}」的任务")
            if len(hits) > 1:
                options = "、".join(f"#{t['id']} {t['title']}" for t in hits[:5])
                return _fail(f"匹配到多项，请用 #ID 指定：{options}")
            task_id = int(hits[0]["id"])
        try:
            task = await asyncio.to_thread(repo.plan_task, task_id, args.day)
        except KeyError:
            return _fail(f"任务 #{task_id} 不存在")
        where = task["plan_date"] or "未排期"
        return _ok(f"已把 #{task['id']} {task['title']} 排到 {where}", task=task, view="plan")


ALL_TOOLS: tuple[type[BaseTool], ...] = (
    TaskCreateTool, TaskListTool, TaskCompleteTool, TaskUpdateTool, TaskDeleteTool,
    TaskSummaryTool, TaskStatsTool, TaskExportTool,
    PlanViewTool, PlanMoveTool,
    CodeSearchTool, CodeReadTool, CodeGrepTool, CodeGlobTool, CodeIndexTool, CodeOutlineTool,
    CodeWriteTool, CodePatchTool, CodeMkdirTool, CodeMoveTool, CodeDeleteTool, CodeRunTool,
    CodeWritesTool, CodeRevertTool, CodeSpacesTool, CodeSpaceUseTool, CodeSpaceAddTool,
    PlanDecisionTool,
    DocTocTool, DocSectionTool, DocSearchTool, DocIndexTool, DocVerifyTool,
    DbQueryTool, DbTablesTool,
    MemoryRememberTool, MemoryRecallTool, CurrentTimeTool,
    GroupCreateTool, GroupTopicTool, GroupStepTool, TaskRunTool, TaskReviewTool,
    # 不需要空间/审计包装的能力，直接注册 openharness 原生工具
    WebFetchTool, WebSearchTool,
)


class RunPermission(PermissionChecker):
    def evaluate(self, tool_name, **kwargs):
        from openharness.permissions.checker import PermissionDecision
        decision = super().evaluate(tool_name, **kwargs)
        from workbench.run_permissions import interactive
        if decision.allowed and (tool_name == "project_terminal" or tool_name.startswith("mcp__")
                                 or (tool_name == "computer" and codewrite.current_run())
                                 or (interactive.get() and tool_name in {"web_search", "web_fetch", "code_write", "code_patch"})):
            return PermissionDecision(allowed=False, requires_confirmation=True, reason="需要逐次人工批准")
        return decision


class WorkbenchRuntime:
    """把工具注册表、权限判定、审计与执行上下文收在一处。"""

    def __init__(self) -> None:
        # openharness BashTool 按 UTF-8 解码子进程输出；Windows 上 Python 默认
        # 跟随控制台码页（GBK），这里统一子进程编码，避免验证命令中文输出乱码。
        os.environ.setdefault("PYTHONIOENCODING", "utf-8")
        os.environ.setdefault("PYTHONUTF8", "1")
        self.registry = CachingToolRegistry()
        for cls in ALL_TOOLS:
            self.registry.register(cls())
        mode = settings.permission_mode
        if mode == "readonly":
            perm = PermissionSettings(
                mode=PermissionMode.PLAN,
                denied_commands=["rm -rf *", "DROP TABLE *", "format *"],
            )
        elif mode == "auto":
            perm = PermissionSettings(mode=PermissionMode.FULL_AUTO)
        else:
            perm = PermissionSettings(
                mode=PermissionMode.DEFAULT,
                allowed_tools=list(_SAFE_WRITES),
                denied_commands=["rm -rf *", "DROP TABLE *", "format *"],
            )
        self.permission = RunPermission(perm)
        active = spaces.active_space()
        self.context = ToolExecutionContext(
            cwd=active["root"],
            metadata={
                "workbench": True,
                "permission_mode": mode,
                "code_root": active["root"],
                "ws_id": active["id"],
                "ws_name": active["name"],
            },
        )

    def schemas(self) -> list[dict[str, Any]]:
        return self.registry.to_api_schema()

    def catalog(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "capability": getattr(t, "capability", "read"),
                "schema": t.to_api_schema()["input_schema"],
            }
            for t in self.registry.list_tools()
        ]

    async def call(self, name: str, args: dict[str, Any] | None = None, actor: str = "chat") -> dict[str, Any]:
        args = dict(args or {})
        tool = self.registry.get(name)
        if tool is None:
            audit(name, "unknown", args, False, "工具不存在", actor)
            return {"ok": False, "tool": name, "output": f"未知工具：{name}", "data": {}}
        capability = getattr(tool, "capability", "read")
        try:
            model = tool.input_model.model_validate(args)
        except Exception as exc:
            audit(name, capability, args, False, f"参数校验失败：{exc}", actor)
            return {"ok": False, "tool": name, "output": f"参数不合法：{exc}", "data": {}}

        decision = self.permission.evaluate(
            name,
            is_read_only=tool.is_read_only(model),
            file_path=args.get("path") or args.get("src") or args.get("dst"),
            command=args.get("command") or args.get("sql"),
        )
        if not decision.allowed:
            detail = decision.reason or "权限拒绝"
            if decision.requires_confirmation:
                detail += "（需要人工确认）"
            audit(name, capability, args, False, detail, actor)
            return {"ok": False, "tool": name, "output": detail, "data": {}, "denied": True}

        try:
            result: ToolResult = await tool.execute(model, self.context)
        except Exception as exc:
            audit(name, capability, args, False, f"{type(exc).__name__}: {exc}", actor)
            return {"ok": False, "tool": name, "output": f"执行失败：{type(exc).__name__}: {exc}", "data": {}}
        data = result.metadata.get("data", {}) if result.metadata else {}
        audit(name, capability, args, not result.is_error, result.output[:300], actor)
        return {
            "ok": not result.is_error,
            "tool": name,
            "output": result.output,
            "data": data,
            "capability": capability,
            "view": data.get("view") if isinstance(data, dict) else None,
        }


runtime = WorkbenchRuntime()
