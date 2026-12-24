"""子任务：一条任务（tasks）可拆成多个子任务，独立状态流。

子任务挂在父任务（task_id）下，有自己的 todo/doing/done 状态流与优先级、
负责人。来源分两类：``web``（人在界面上手工加）与 ``discussion``（讨论组
主持人总结时自动拆，带 discussion_id 回链到群）。

父任务状态自动汇总：全部 done → 父 done；有 doing → 父 doing；否则保持
todo。汇总只在子任务增删改时触发，不覆盖父任务的手工归档（archived）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from workbench import repo
from workbench.db import connection, transaction

STATUSES = ("todo", "doing", "done")
PRIORITIES = ("low", "medium", "high", "urgent")
STATUS_LABELS = {"todo": "待办", "doing": "进行中", "done": "已完成"}
PRIORITY_LABELS = {"low": "低", "medium": "中", "high": "高", "urgent": "紧急"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _decode(row: Any) -> dict[str, Any]:
    item = dict(row)
    for key in ("id", "task_id", "discussion_id"):
        item[key] = int(item.get(key) or 0)
    item["status_label"] = STATUS_LABELS.get(item.get("status"), item.get("status"))
    item["priority_label"] = PRIORITY_LABELS.get(item.get("priority"), item.get("priority"))
    return item


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def list_subtasks(task_id: int) -> list[dict[str, Any]]:
    rows = connection().execute(
        "SELECT * FROM subtasks WHERE task_id=? ORDER BY id", (int(task_id),)
    ).fetchall()
    return [_decode(r) for r in rows]


def get_subtask(subtask_id: int) -> dict[str, Any]:
    row = connection().execute("SELECT * FROM subtasks WHERE id=?", (int(subtask_id),)).fetchone()
    if row is None:
        raise KeyError(f"子任务 {subtask_id} 不存在")
    return _decode(row)


def subtask_counts(task_id: int) -> dict[str, int]:
    """父任务概览用：各状态数量，供前端徽标与汇总判断。"""
    rows = connection().execute(
        "SELECT status, COUNT(*) AS n FROM subtasks WHERE task_id=? GROUP BY status",
        (int(task_id),),
    ).fetchall()
    counts = {"todo": 0, "doing": 0, "done": 0, "total": 0}
    for row in rows:
        key = row["status"]
        if key in counts:
            counts[key] = int(row["n"] or 0)
        counts["total"] += int(row["n"] or 0)
    return counts


# ---------------------------------------------------------------------------
# 写
# ---------------------------------------------------------------------------


def create_subtask(
    task_id: int,
    title: str,
    note: str = "",
    status: str = "todo",
    priority: str = "medium",
    assignee: str = "",
    source: str = "web",
    discussion_id: int = 0,
) -> dict[str, Any]:
    repo.get_task(int(task_id))  # 校验父任务存在
    title = str(title).strip()
    if not title:
        raise ValueError("子任务标题不能为空")
    if len(title) > 300:
        raise ValueError("子任务标题过长（上限 300 字）")
    status = status if status in STATUSES else "todo"
    priority = priority if priority in PRIORITIES else "medium"
    ts = _now()
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO subtasks(task_id,title,note,status,priority,assignee,source,discussion_id,"
            "created_at,updated_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                int(task_id), title, str(note).strip()[:2000], status, priority,
                str(assignee).strip(), source, int(discussion_id or 0),
                ts, ts, ts if status == "done" else "",
            ),
        )
        sid = int(cur.lastrowid or 0)
    _sync_parent(int(task_id))
    return get_subtask(sid)


def update_subtask(subtask_id: int, **fields: Any) -> dict[str, Any]:
    current = get_subtask(subtask_id)
    allowed = {
        k: v for k, v in fields.items()
        if k in ("title", "note", "status", "priority", "assignee") and v is not None
    }
    if not allowed:
        return current
    if "status" in allowed and allowed["status"] not in STATUSES:
        raise ValueError(f"非法状态：{allowed['status']}")
    if "priority" in allowed and allowed["priority"] not in PRIORITIES:
        raise ValueError(f"非法优先级：{allowed['priority']}")
    if "title" in allowed:
        title = str(allowed["title"]).strip()
        if not title:
            raise ValueError("子任务标题不能为空")
        allowed["title"] = title[:300]
    if allowed.get("status") == "done" and current["status"] != "done":
        allowed["completed_at"] = _now()
    elif allowed.get("status") and allowed["status"] != "done":
        allowed["completed_at"] = ""
    allowed["updated_at"] = _now()
    sets = ", ".join(f"{k}=?" for k in allowed)
    with transaction() as conn:
        conn.execute(
            f"UPDATE subtasks SET {sets} WHERE id=?", (*allowed.values(), subtask_id)
        )
    _sync_parent(current["task_id"])
    return get_subtask(subtask_id)


def delete_subtask(subtask_id: int) -> bool:
    current = get_subtask(subtask_id)
    with transaction() as conn:
        conn.execute("DELETE FROM subtasks WHERE id=?", (subtask_id,))
    _sync_parent(current["task_id"])
    return True


def create_from_plan(
    task_id: int, plan: list[dict[str, Any]], discussion_id: int = 0
) -> list[dict[str, Any]]:
    """批量落地讨论组拆出的子任务清单，逐条写入后统一触发一次父任务汇总。

    plan 里的每项形如 ``{"title": "...", "note": "...", "priority": "...", "assignee": "..."}``。
    """
    created: list[dict[str, Any]] = []
    for item in plan:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        created.append(
            create_subtask(
                task_id,
                title,
                note=str(item.get("note") or "")[:2000],
                priority=str(item.get("priority") or "medium"),
                assignee=str(item.get("assignee") or ""),
                source="discussion" if discussion_id else "web",
                discussion_id=discussion_id,
            )
        )
    return created


def refresh_from_plan(
    task_id: int, plan: list[dict[str, Any]], discussion_id: int
) -> list[dict[str, Any]]:
    """重审/修正总结后重拆子任务：替换本讨论拆出的未完成项，已完成项保留。"""
    rows = connection().execute(
        "SELECT id FROM subtasks WHERE task_id=? AND discussion_id=? AND source='discussion' "
        "AND status<>'done'",
        (int(task_id), int(discussion_id)),
    ).fetchall()
    for row in rows:
        delete_subtask(int(row["id"]))
    return create_from_plan(int(task_id), plan, int(discussion_id))


# ---------------------------------------------------------------------------
# 父任务状态自动汇总
# ---------------------------------------------------------------------------


def _sync_parent(task_id: int) -> None:
    """按子任务推导父任务状态，除非父任务已被归档（不打扰归档）。"""
    try:
        parent = repo.get_task(int(task_id))
    except KeyError:
        return
    if parent.get("status") == "archived":
        return
    counts = subtask_counts(int(task_id))
    if counts["total"] == 0:
        return  # 没有子任务时不干预父任务
    if counts["done"] == counts["total"]:
        new_status = "done"
    elif counts["doing"] > 0:
        new_status = "doing"
    else:
        new_status = "todo"
    # 待验收任务不被子任务汇总降级（验收流转由验收接口管理）；
    # 只有子任务被重开（出现 doing）才退回进行中
    if parent.get("status") == "review" and new_status != "doing":
        return
    if parent.get("status") != new_status:
        repo.update_task(int(task_id), status=new_status)
