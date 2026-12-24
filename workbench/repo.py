"""任务仓储：待办 / 进行中 / 已完成 / 汇总 / 统计。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from workbench.db import connection, transaction

STATUSES = ("todo", "doing", "review", "done", "archived")
PRIORITIES = ("low", "medium", "high", "urgent")
STATUS_LABELS = {
    "todo": "待办", "doing": "进行中", "review": "待验收",
    "done": "已完成", "archived": "已归档",
}
PRIORITY_LABELS = {"low": "低", "medium": "中", "high": "高", "urgent": "紧急"}
EDITABLE_FIELDS = frozenset(
    {"title", "description", "status", "priority", "assignee", "tags",
     "due_date", "summary", "metadata", "source",
     "req_id", "est_days", "act_days", "plan_date", "link",
     "review_note", "review_at"}
)

# ---------------------------------------------------------------------------
# 日期工具：计划日 / 小记都按本地日历日
# ---------------------------------------------------------------------------


def today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _day(value: Any) -> str:
    """归一化成 YYYY-MM-DD，非法输入返回空串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _shift(day: str, offset: int) -> str:
    return (datetime.strptime(_day(day) or today(), "%Y-%m-%d")
            + timedelta(days=offset)).strftime("%Y-%m-%d")


def week_start(day: str = "") -> str:
    """本周一。"""
    base = datetime.strptime(_day(day) or today(), "%Y-%m-%d")
    return (base - timedelta(days=base.weekday())).strftime("%Y-%m-%d")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _decode(row: Any) -> dict[str, Any]:
    item = dict(row)
    for key in ("tags", "metadata"):
        try:
            item[key] = json.loads(item.get(key) or ("[]" if key == "tags" else "{}"))
        except (ValueError, TypeError):
            item[key] = [] if key == "tags" else {}
    item["status_label"] = STATUS_LABELS.get(item["status"], item["status"])
    item["priority_label"] = PRIORITY_LABELS.get(item["priority"], item["priority"])
    return item


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def create_task(
    title: str,
    description: str = "",
    status: str = "todo",
    priority: str = "medium",
    assignee: str = "",
    tags: list[str] | None = None,
    due_date: str = "",
    source: str = "web",
    summary: str = "",
    req_id: int = 0,
    est_days: float = 0.0,
    plan_date: str = "",
    link: str = "",
) -> dict[str, Any]:
    title = str(title).strip()
    if not title:
        raise ValueError("任务标题不能为空")
    if len(title) > 300:
        raise ValueError("任务标题过长（上限 300 字）")
    status = status if status in STATUSES else "todo"
    priority = priority if priority in PRIORITIES else "medium"
    ts = now()
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO tasks(title,description,status,priority,assignee,tags,source,"
            "due_date,summary,metadata,req_id,est_days,act_days,plan_date,link,"
            "created_at,updated_at,completed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                title, str(description).strip()[:8000], status, priority,
                str(assignee).strip(), _json(tags or []), source, str(due_date).strip(),
                str(summary).strip(), "{}",
                int(req_id or 0), round(float(est_days or 0), 2), 0.0,
                _day(plan_date), str(link).strip()[:500],
                ts, ts, ts if status == "done" else "",
            ),
        )
        tid = cur.lastrowid
    return get_task(int(tid))  # type: ignore[arg-type]


def get_task(task_id: int) -> dict[str, Any]:
    row = connection().execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise KeyError(f"任务 {task_id} 不存在")
    return _decode(row)


def list_tasks(
    status: str | None = None,
    query: str = "",
    tag: str = "",
    limit: int = 300,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM tasks WHERE 1=1"
    args: list[Any] = []
    if status in STATUSES:
        sql += " AND status=?"
        args.append(status)
    elif status == "open":
        sql += " AND status IN ('todo','doing')"
    if query.strip():
        sql += " AND (title LIKE ? OR description LIKE ? OR summary LIKE ?)"
        like = f"%{query.strip()}%"
        args.extend([like, like, like])
    sql += " ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 "
    sql += "WHEN 'medium' THEN 2 ELSE 3 END, id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    rows = connection().execute(sql, args).fetchall()
    items = [_decode(r) for r in rows]
    if tag.strip():
        items = [i for i in items if tag.strip() in i["tags"]]
    return items


def search_tasks(query: str) -> list[dict[str, Any]]:
    """按标题模糊找任务，用于「完成 XX」这类指令定位目标。"""
    q = (query or "").strip()
    if not q:
        return []
    exact = list_tasks(query=q, limit=50)
    if exact:
        return exact
    # 退化为关键词：任一连续片段命中
    tokens = [t for t in re.split(r"\s+", q) if len(t) >= 2][:4]
    candidates = list_tasks(limit=300)
    scored: list[tuple[int, dict[str, Any]]] = []
    for item in candidates:
        text = f"{item['title']} {item['description']}".lower()
        score = sum(1 for t in tokens if t.lower() in text)
        if score:
            scored.append((score, item))
    scored.sort(key=lambda pair: (-pair[0], -pair[1]["id"]))
    return [item for _, item in scored[:10]]


def update_task(task_id: int, **fields: Any) -> dict[str, Any]:
    current = get_task(task_id)
    allowed = {k: v for k, v in fields.items() if k in EDITABLE_FIELDS}
    if not allowed:
        return current
    if "status" in allowed and allowed["status"] not in STATUSES:
        raise ValueError(f"非法状态：{allowed['status']}")
    if "priority" in allowed and allowed["priority"] not in PRIORITIES:
        raise ValueError(f"非法优先级：{allowed['priority']}")
    for key in ("est_days", "act_days"):
        if key in allowed:
            allowed[key] = round(float(allowed[key] or 0), 2)
    if "req_id" in allowed:
        allowed["req_id"] = int(allowed["req_id"] or 0)
    if "plan_date" in allowed:
        allowed["plan_date"] = _day(allowed["plan_date"])
    for key in ("tags", "metadata"):
        if key in allowed and not isinstance(allowed[key], str):
            allowed[key] = _json(allowed[key])
    if allowed.get("status") == "done" and current["status"] != "done":
        allowed["completed_at"] = now()
    elif allowed.get("status") and allowed["status"] != "done":
        allowed["completed_at"] = ""
    allowed["updated_at"] = now()
    sets = ", ".join(f"{k}=?" for k in allowed)
    with transaction() as conn:
        conn.execute(
            f"UPDATE tasks SET {sets} WHERE id=?",
            (*allowed.values(), task_id),
        )
    return get_task(task_id)


def complete_task(task_id: int, summary: str = "") -> dict[str, Any]:
    current = get_task(task_id)
    merged = summary.strip() or current["summary"] or current["description"][:200]
    return update_task(task_id, status="done", summary=merged)


# ---------------------------------------------------------------------------
# 产品验收流：执行人「接口测完」提交 → 产品验收通过 / 打回
# ---------------------------------------------------------------------------


def submit_review(task_id: int, note: str = "") -> dict[str, Any]:
    """执行人测完接口后提交验收：doing/review → review，备注测试情况。"""
    current = get_task(task_id)
    if current["status"] not in ("doing", "review"):
        raise ValueError(f"任务当前是「{current['status_label']}」，执行中才能提交验收")
    return update_task(
        task_id, status="review", review_note=str(note or "").strip()[:2000], review_at=now()
    )


def accept_review(task_id: int) -> dict[str, Any]:
    """产品验收通过：review → done。"""
    current = get_task(task_id)
    if current["status"] != "review":
        raise ValueError(f"任务当前是「{current['status_label']}」，不在待验收状态")
    return update_task(task_id, status="done", review_at=now())


def reject_review(task_id: int, note: str = "") -> dict[str, Any]:
    """产品打回：review → doing，验收意见写进 review_note 供执行人看。"""
    current = get_task(task_id)
    if current["status"] != "review":
        raise ValueError(f"任务当前是「{current['status_label']}」，不在待验收状态")
    text = str(note or "").strip()
    if not text:
        raise ValueError("打回时请写清验收意见，执行人要按这个改")
    return update_task(task_id, status="doing", review_note=text[:2000], review_at=now())


def delete_task(task_id: int) -> bool:
    with transaction() as conn:
        cur = conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        return cur.rowcount > 0


def clear_tasks() -> int:
    with transaction() as conn:
        cur = conn.execute("DELETE FROM tasks")
        return cur.rowcount


def stats(days: int = 14) -> dict[str, Any]:
    rows = connection().execute("SELECT * FROM tasks").fetchall()
    items = [_decode(r) for r in rows]
    by_status = {s: 0 for s in STATUSES}
    by_priority = {p: 0 for p in PRIORITIES}
    by_assignee: dict[str, int] = {}
    by_tag: dict[str, int] = {}
    for item in items:
        by_status[item["status"]] = by_status.get(item["status"], 0) + 1
        by_priority[item["priority"]] = by_priority.get(item["priority"], 0) + 1
        who = item["assignee"] or "未分配"
        by_assignee[who] = by_assignee.get(who, 0) + 1
        for tag in item["tags"]:
            by_tag[tag] = by_tag.get(tag, 0) + 1
    done = by_status.get("done", 0)
    total = len(items)

    # 近 N 天完成趋势
    today = datetime.now(timezone.utc).date()
    trend: list[dict[str, Any]] = []
    for offset in range(days - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        count = sum(
            1 for i in items
            if i["status"] == "done" and (i["completed_at"] or "")[:10] == day
        )
        trend.append({"date": day, "completed": count})

    durations = []
    for item in items:
        if item["status"] == "done" and item["completed_at"]:
            try:
                start = datetime.fromisoformat(item["created_at"])
                end = datetime.fromisoformat(item["completed_at"])
                durations.append((end - start).total_seconds() / 3600)
            except ValueError:
                pass

    # 每月 token 用量：执行台每次运行的 token_usage（输入/输出/回合）按月聚合。
    # 只统计真烧了 token 的运行（input+output>0），queued/空跑不进数。
    token_months: dict[str, dict[str, int]] = {}
    for r in connection().execute(
        "SELECT created_at, token_usage FROM task_runs ORDER BY id"
    ).fetchall():
        month = str(r["created_at"] or "")[:7]
        if not re.match(r"^\d{4}-\d{2}$", month):
            continue
        try:
            usage = json.loads(r["token_usage"] or "{}")
        except json.JSONDecodeError:
            usage = {}
        if not isinstance(usage, dict):
            usage = {}
        inp = sum(int((b or {}).get("input") or 0) for b in usage.values() if isinstance(b, dict))
        out = sum(int((b or {}).get("output") or 0) for b in usage.values() if isinstance(b, dict))
        turns = sum(int((b or {}).get("turns") or 0) for b in usage.values() if isinstance(b, dict))
        if inp <= 0 and out <= 0:
            continue
        bucket = token_months.setdefault(
            month, {"month": month, "input": 0, "output": 0, "turns": 0, "runs": 0}
        )
        bucket["input"] += inp
        bucket["output"] += out
        bucket["turns"] += turns
        bucket["runs"] += 1
    months = sorted(token_months.values(), key=lambda m: m["month"], reverse=True)
    # created_at 存的是本地时区时间戳，「本月」按本地时间取，避免月边界和 UTC 错位。
    this = datetime.now().astimezone().strftime("%Y-%m")
    token_this_month = next(
        (m for m in months if m["month"] == this),
        {"month": this, "input": 0, "output": 0, "turns": 0, "runs": 0},
    )

    return {
        "total": total,
        "done": done,
        "open": by_status.get("todo", 0) + by_status.get("doing", 0),
        "completion_rate": round(done / total * 100, 1) if total else 0.0,
        "avg_completion_hours": round(sum(durations) / len(durations), 1) if durations else 0.0,
        "by_status": by_status,
        "by_priority": by_priority,
        "by_assignee": dict(sorted(by_assignee.items(), key=lambda kv: -kv[1])),
        "by_tag": dict(sorted(by_tag.items(), key=lambda kv: -kv[1])[:12]),
        "trend": trend,
        "token_months": months[:12],
        "token_this_month": token_this_month,
        "status_labels": STATUS_LABELS,
        "priority_labels": PRIORITY_LABELS,
    }


def build_summary(days: int | None = None) -> dict[str, Any]:
    """生成可直接进页面 / 打印的汇总。"""
    items = list_tasks(limit=1000)
    if days is not None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        items = [i for i in items if i["created_at"] >= cutoff or i["updated_at"] >= cutoff]
    grouped: dict[str, list[dict[str, Any]]] = {s: [] for s in STATUSES}
    for item in items:
        grouped.setdefault(item["status"], []).append(item)
    lines = [f"任务汇总（共 {len(items)} 项）"]
    for status in STATUSES:
        group = grouped.get(status, [])
        if not group:
            continue
        lines.append(f"\n【{STATUS_LABELS[status]}】{len(group)} 项")
        for item in group[:40]:
            mark = f"#{item['id']}"
            extra = f" · {item['summary']}" if item["summary"] else ""
            lines.append(f"  - {mark} [{item['priority_label']}] {item['title']}{extra}")
    return {
        "generated_at": now(),
        "scope_days": days,
        "text": "\n".join(lines),
        "groups": {STATUS_LABELS[s]: grouped.get(s, []) for s in STATUSES},
        "counts": {STATUS_LABELS[s]: len(grouped.get(s, [])) for s in STATUSES},
        "stats": stats(),
    }


# ---------------------------------------------------------------------------
# 会话与消息
# ---------------------------------------------------------------------------


def ensure_session(session_id: str, title: str = "") -> str:
    ts = now()
    with transaction() as conn:
        conn.execute(
            "INSERT INTO sessions(id,title,created_at,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at",
            (session_id, title or "新会话", ts, ts),
        )
    return session_id


def add_message(session_id: str, role: str, content: str, actions: list[Any] | None = None) -> int:
    ensure_session(session_id)
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO messages(session_id,role,content,actions,created_at) VALUES(?,?,?,?,?)",
            (session_id, role, content, _json(actions or []), now()),
        )
        return int(cur.lastrowid)


def get_messages(session_id: str, limit: int = 50) -> list[dict[str, Any]]:
    rows = connection().execute(
        "SELECT * FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
        (session_id, max(1, min(int(limit), 200))),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["actions"] = json.loads(item["actions"] or "[]")
        except ValueError:
            item["actions"] = []
        out.append(item)
    return list(reversed(out))


def list_sessions() -> list[dict[str, Any]]:
    return [
        dict(r) for r in connection().execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT 50"
        ).fetchall()
    ]


def recent_audit(limit: int = 50) -> list[dict[str, Any]]:
    rows = connection().execute(
        "SELECT * FROM audit ORDER BY id DESC LIMIT ?",
        (max(1, min(int(limit), 300)),),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["ok"] = bool(item["ok"])
        try:
            item["args"] = json.loads(item["args"] or "{}")
        except ValueError:
            item["args"] = {}
        out.append(item)
    return out


# ===========================================================================
# 需求（任务的父级）
# ===========================================================================

REQ_KINDS = ("feature", "bug", "debt", "ops")
REQ_STATUSES = ("open", "doing", "done", "paused")
REQ_KIND_LABELS = {"feature": "需求", "bug": "缺陷", "debt": "技术债", "ops": "运维"}
REQ_STATUS_LABELS = {"open": "待开始", "doing": "进行中", "done": "已完成", "paused": "已暂停"}


def create_requirement(
    title: str,
    code: str = "",
    kind: str = "feature",
    priority: str = "medium",
    owner: str = "",
    link: str = "",
    note: str = "",
) -> dict[str, Any]:
    title = str(title).strip()
    if not title:
        raise ValueError("需求标题不能为空")
    kind = kind if kind in REQ_KINDS else "feature"
    priority = priority if priority in PRIORITIES else "medium"
    ts = now()
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO requirements(code,title,kind,status,priority,owner,link,note,"
            "created_at,updated_at,done_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (str(code).strip()[:60], title[:300], kind, "open", priority,
             str(owner).strip(), str(link).strip()[:500], str(note).strip()[:4000],
             ts, ts, ""),
        )
        rid = int(cur.lastrowid)  # type: ignore[arg-type]
    return get_requirement(rid)


def _req_decode(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["kind_label"] = REQ_KIND_LABELS.get(item["kind"], item["kind"])
    item["status_label"] = REQ_STATUS_LABELS.get(item["status"], item["status"])
    item["priority_label"] = PRIORITY_LABELS.get(item["priority"], item["priority"])
    total = item.get("est_days") or 0.0
    done = item.get("done_days") or 0.0
    if total > 0:
        item["progress"] = int(round(min(1.0, done / total) * 100))
    else:
        n = item.get("task_total") or 0
        item["progress"] = int(round((item.get("task_done") or 0) / n * 100)) if n else 0
    return item


_REQ_SELECT = """
SELECT r.*,
       (SELECT COUNT(*) FROM tasks t WHERE t.req_id=r.id) AS task_total,
       (SELECT COUNT(*) FROM tasks t WHERE t.req_id=r.id AND t.status='done') AS task_done,
       (SELECT COALESCE(SUM(t.est_days),0) FROM tasks t WHERE t.req_id=r.id) AS est_days,
       (SELECT COALESCE(SUM(t.act_days),0) FROM tasks t WHERE t.req_id=r.id AND t.status='done') AS done_days
FROM requirements r
"""


def get_requirement(req_id: int) -> dict[str, Any]:
    row = connection().execute(_REQ_SELECT + " WHERE r.id=?", (req_id,)).fetchone()
    if row is None:
        raise KeyError(f"需求 {req_id} 不存在")
    return _req_decode(row)


def list_requirements(status: str = "", limit: int = 200) -> list[dict[str, Any]]:
    sql = _REQ_SELECT
    args: list[Any] = []
    if status in REQ_STATUSES:
        sql += " WHERE r.status=?"
        args.append(status)
    sql += " ORDER BY CASE r.status WHEN 'doing' THEN 0 WHEN 'open' THEN 1 "
    sql += "WHEN 'paused' THEN 2 ELSE 3 END, CASE r.priority WHEN 'urgent' THEN 0 "
    sql += "WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, r.id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    return [_req_decode(r) for r in connection().execute(sql, args).fetchall()]


def update_requirement(req_id: int, **fields: Any) -> dict[str, Any]:
    allowed = {
        k: v for k, v in fields.items()
        if k in ("code", "title", "kind", "status", "priority", "owner", "link", "note")
    }
    if not allowed:
        return get_requirement(req_id)
    if "kind" in allowed and allowed["kind"] not in REQ_KINDS:
        raise ValueError(f"非法需求类型：{allowed['kind']}")
    if "priority" in allowed and allowed["priority"] not in PRIORITIES:
        raise ValueError(f"非法优先级：{allowed['priority']}")
    if "status" in allowed:
        if allowed["status"] not in REQ_STATUSES:
            raise ValueError(f"非法需求状态：{allowed['status']}")
        allowed["done_at"] = now() if allowed["status"] == "done" else ""
    allowed["updated_at"] = now()
    sets = ", ".join(f"{k}=?" for k in allowed)
    with transaction() as conn:
        conn.execute(f"UPDATE requirements SET {sets} WHERE id=?", (*allowed.values(), req_id))
    return get_requirement(req_id)


def delete_requirement(req_id: int) -> bool:
    """删除需求，其下任务退回未归属（不连删，避免误删任务）。"""
    with transaction() as conn:
        conn.execute("UPDATE tasks SET req_id=0 WHERE req_id=?", (req_id,))
        cur = conn.execute("DELETE FROM requirements WHERE id=?", (req_id,))
        return cur.rowcount > 0


# ===========================================================================
# 计划：按天排、按周看、未排期池
# ===========================================================================


def _task_order() -> str:
    return (
        " ORDER BY CASE status WHEN 'doing' THEN 0 WHEN 'todo' THEN 1 ELSE 2 END,"
        " CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1"
        " WHEN 'medium' THEN 2 ELSE 3 END, plan_date, id"
    )


def requirement_tasks(req_id: int) -> list[dict[str, Any]]:
    """取需求下的任务，按状态与优先级排序。"""
    rows = connection().execute(
        "SELECT * FROM tasks WHERE req_id=?" + _task_order(), (req_id,)
    ).fetchall()
    return [_decode(r) for r in rows]


def day_plan(day: str = "") -> dict[str, Any]:
    target = _day(day) or today()
    rows = connection().execute(
        "SELECT * FROM tasks WHERE plan_date=?" + _task_order(), (target,)
    ).fetchall()
    items = [_decode(r) for r in rows]
    open_items = [t for t in items if t["status"] != "done"]
    return {
        "day": target,
        "tasks": items,
        "total": len(items),
        "done": len(items) - len(open_items),
        "est_days": round(sum(float(t["est_days"] or 0) for t in open_items), 2),
        "act_days": round(sum(float(t["act_days"] or 0) for t in items if t["status"] == "done"), 2),
    }


def unscheduled_tasks(limit: int = 200) -> list[dict[str, Any]]:
    rows = connection().execute(
        "SELECT * FROM tasks WHERE plan_date='' AND status IN ('todo','doing')"
        + _task_order() + " LIMIT ?",
        (max(1, min(int(limit), 500)),),
    ).fetchall()
    return [_decode(r) for r in rows]


def plan_task(task_id: int, day: str) -> dict[str, Any]:
    return update_task(task_id, plan_date=_day(day))


def plan_bulk(task_ids: list[int], day: str) -> int:
    target = _day(day)
    ids = [int(i) for i in task_ids if str(i).strip().isdigit()]
    if not ids:
        return 0
    marks = ",".join("?" for _ in ids)
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE tasks SET plan_date=?, updated_at=? WHERE id IN ({marks})",
            (target, now(), *ids),
        )
        return cur.rowcount


def _span_days(start: str, est: float) -> list[str]:
    """任务占用的连续工作日：从排期日起铺 ceil(人天) 天，跳过周末。"""
    whole = int(est)
    n = max(1, min(90, whole + (1 if est > whole else 0)))
    out: list[str] = []
    d = datetime.strptime(start, "%Y-%m-%d")
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)
    return out


def week_plan(start: str = "") -> dict[str, Any]:
    first = week_start(start)
    days = [_shift(first, i) for i in range(7)]
    # 起点早于窗口的任务也可能铺进本周，所以只限上界，交集在 Python 里算
    rows = connection().execute(
        "SELECT * FROM tasks WHERE plan_date != '' AND plan_date <= ?" + _task_order(),
        (days[-1],),
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {d: [] for d in days}
    loads: dict[str, float] = {d: 0.0 for d in days}
    done_count: dict[str, int] = {d: 0 for d in days}
    for row in rows:
        item = _decode(row)
        pd = item["plan_date"]
        if item["status"] == "done":
            if pd in grouped:
                grouped[pd].append({**item, "day_load": 0.0, "span_day": 1, "span_total": 1})
                done_count[pd] += 1
            continue
        est = float(item["est_days"] or 0)
        span = _span_days(pd, est)
        if span[-1] < days[0]:
            continue
        remaining = est
        for i, d in enumerate(span):
            take = min(1.0, remaining) if remaining > 0 else 0.0
            remaining = round(remaining - take, 2)
            if d in grouped:
                grouped[d].append({
                    **item, "day_load": round(take, 2),
                    "span_day": i + 1, "span_total": len(span),
                })
                loads[d] += take
    week = []
    for d in days:
        week.append({
            "day": d,
            "weekday": "一二三四五六日"[days.index(d)],
            "is_today": d == today(),
            "tasks": grouped[d],
            "est_days": round(loads[d], 2),
            "done": done_count[d],
        })
    return {
        "start": days[0],
        "end": days[-1],
        "days": week,
        "total_days": round(sum(loads.values()), 2),
        "unscheduled": unscheduled_tasks(60),
    }


# ===========================================================================
# 日小记 / 周总结
# ===========================================================================


def get_daily(day: str = "") -> dict[str, Any]:
    target = _day(day) or today()
    row = connection().execute("SELECT * FROM daily_notes WHERE day=?", (target,)).fetchone()
    if row:
        return dict(row)
    return {"day": target, "done": "", "blocked": "", "next": "", "hours": 0.0, "exists": False}


def save_daily(
    day: str = "",
    done: str | None = None,
    blocked: str | None = None,
    next: str | None = None,
    hours: float | None = None,
) -> dict[str, Any]:
    target = _day(day) or today()
    current = get_daily(target)
    merged = {
        "done": current["done"] if done is None else str(done).strip()[:8000],
        "blocked": current["blocked"] if blocked is None else str(blocked).strip()[:4000],
        "next": current["next"] if next is None else str(next).strip()[:4000],
        "hours": float(current.get("hours") or 0) if hours is None else round(float(hours), 2),
    }
    ts = now()
    with transaction() as conn:
        conn.execute(
            "INSERT INTO daily_notes(day,done,blocked,next,hours,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET "
            "done=excluded.done, blocked=excluded.blocked, next=excluded.next, "
            "hours=excluded.hours, updated_at=excluded.updated_at",
            (target, merged["done"], merged["blocked"], merged["next"],
             merged["hours"], current.get("created_at") or ts, ts),
        )
    result = get_daily(target)
    result["exists"] = True
    return result


def daily_draft(day: str = "") -> dict[str, Any]:
    """按当天完成 / 计划的任务生成小记草稿，供人工改写。"""
    target = _day(day) or today()
    rows = connection().execute(
        "SELECT * FROM tasks WHERE (plan_date=? OR substr(completed_at,1,10)=?)"
        " AND status='done'" + _task_order(),
        (target, target),
    ).fetchall()
    done_items = [_decode(r) for r in rows]
    doing = [
        _decode(r) for r in connection().execute(
            "SELECT * FROM tasks WHERE plan_date=? AND status='doing'" + _task_order(),
            (target,),
        ).fetchall()
    ]
    lines = []
    for t in done_items:
        days = f"（{t['act_days'] or t['est_days']} 人天）" if (t["act_days"] or t["est_days"]) else ""
        lines.append(f"- {t['title']}{days}")
    done_text = "\n".join(lines)
    next_text = "\n".join(f"- {t['title']}" for t in doing) if doing else ""
    return {
        "day": target,
        "done": done_text,
        "blocked": "",
        "next": next_text,
        "hours": round(sum(float(t["act_days"] or t["est_days"] or 0) for t in done_items), 2),
        "count": len(done_items),
    }


def weekly(day: str = "") -> dict[str, Any]:
    """本周汇总：完成任务、按需求分组、人天、小记，附 Markdown 草稿。"""
    start = week_start(day)
    end = _shift(start, 6)
    rows = connection().execute(
        "SELECT * FROM tasks WHERE substr(completed_at,1,10) BETWEEN ? AND ?"
        " AND status='done'" + _task_order(),
        (start, end),
    ).fetchall()
    done = [_decode(r) for r in rows]
    pending = [
        _decode(r) for r in connection().execute(
            "SELECT * FROM tasks WHERE plan_date BETWEEN ? AND ? AND status IN ('todo','doing')"
            + _task_order(),
            (start, end),
        ).fetchall()
    ]
    reqs = {r["id"]: r for r in list_requirements(limit=200)}
    by_req: dict[int, dict[str, Any]] = {}
    for t in done:
        rid = int(t["req_id"] or 0)
        bucket = by_req.setdefault(rid, {
            "req_id": rid,
            "title": reqs[rid]["title"] if rid in reqs else "未归属需求",
            "tasks": [],
            "days": 0.0,
        })
        bucket["tasks"].append(t["title"])
        bucket["days"] = round(bucket["days"] + float(t["act_days"] or t["est_days"] or 0), 2)
    notes = [
        dict(r) for r in connection().execute(
            "SELECT * FROM daily_notes WHERE day BETWEEN ? AND ? ORDER BY day",
            (start, end),
        ).fetchall()
    ]
    est_total = round(sum(float(t["act_days"] or t["est_days"] or 0) for t in done), 2)
    return {
        "start": start,
        "end": end,
        "done": done,
        "pending": pending,
        "done_count": len(done),
        "pending_count": len(pending),
        "days": est_total,
        "by_requirement": sorted(by_req.values(), key=lambda x: -x["days"]),
        "notes": notes,
        "draft_md": _weekly_markdown(start, end, done, pending, by_req, notes, est_total),
    }


def _weekly_markdown(start, end, done, pending, by_req, notes, days) -> str:
    lines = [f"# 周总结 {start} ~ {end}", ""]
    lines.append(f"完成 **{len(done)}** 项，投入 **{days}** 人天；未完成 {len(pending)} 项。")
    lines.append("")
    if by_req:
        lines.append("## 按需求")
        for bucket in sorted(by_req.values(), key=lambda x: -x["days"]):
            lines.append(f"### {bucket['title']}（{bucket['days']} 人天）")
            lines.extend(f"- {title}" for title in bucket["tasks"])
            lines.append("")
    if notes:
        lines.append("## 每日小记")
        for note in notes:
            summary = (note["done"] or "").strip().replace("\n", "；")
            summary = re.sub(r"^[-*]\s*", "", summary)  # 小记本身常以 - 开头，避免双短横
            if summary:
                lines.append(f"- **{note['day']}**：{summary[:300]}")
        lines.append("")
    if pending:
        lines.append("## 下周继续")
        lines.extend(f"- {t['title']}" for t in pending)
        lines.append("")
    return "\n".join(lines)


# ===========================================================================
# 资源：网页 / 数据库 / 服务器 / 仓库
# ===========================================================================

RES_KINDS = ("web", "db", "server", "repo", "doc", "other")
RES_KIND_LABELS = {
    "web": "网页", "db": "数据库", "server": "服务器",
    "repo": "仓库", "doc": "文档", "other": "其他",
}


def create_resource(
    name: str,
    kind: str = "web",
    url: str = "",
    env_var: str = "",
    note: str = "",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    name = str(name).strip()
    if not name:
        raise ValueError("资源名称不能为空")
    kind = kind if kind in RES_KINDS else "other"
    ts = now()
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO resources(kind,name,url,env_var,note,tags,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (kind, name[:200], str(url).strip()[:800], str(env_var).strip()[:120],
             str(note).strip()[:4000], _json(tags or []), ts, ts),
        )
        rid = int(cur.lastrowid)  # type: ignore[arg-type]
    return get_resource(rid)


def _res_decode(row: Any) -> dict[str, Any]:
    item = dict(row)
    try:
        item["tags"] = json.loads(item.get("tags") or "[]")
    except (ValueError, TypeError):
        item["tags"] = []
    item["kind_label"] = RES_KIND_LABELS.get(item["kind"], item["kind"])
    return item


def get_resource(res_id: int) -> dict[str, Any]:
    row = connection().execute("SELECT * FROM resources WHERE id=?", (res_id,)).fetchone()
    if row is None:
        raise KeyError(f"资源 {res_id} 不存在")
    return _res_decode(row)


def list_resources(kind: str = "", query: str = "", limit: int = 300) -> list[dict[str, Any]]:
    sql = "SELECT * FROM resources WHERE 1=1"
    args: list[Any] = []
    if kind in RES_KINDS:
        sql += " AND kind=?"
        args.append(kind)
    if query.strip():
        sql += " AND (name LIKE ? OR url LIKE ? OR note LIKE ?)"
        like = f"%{query.strip()}%"
        args.extend([like, like, like])
    sql += " ORDER BY kind, name LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    return [_res_decode(r) for r in connection().execute(sql, args).fetchall()]


def update_resource(res_id: int, **fields: Any) -> dict[str, Any]:
    allowed = {
        k: v for k, v in fields.items()
        if k in ("kind", "name", "url", "env_var", "note", "tags")
    }
    if not allowed:
        return get_resource(res_id)
    if "tags" in allowed and not isinstance(allowed["tags"], str):
        allowed["tags"] = _json(allowed["tags"])
    allowed["updated_at"] = now()
    sets = ", ".join(f"{k}=?" for k in allowed)
    with transaction() as conn:
        conn.execute(f"UPDATE resources SET {sets} WHERE id=?", (*allowed.values(), res_id))
    return get_resource(res_id)


def delete_resource(res_id: int) -> bool:
    with transaction() as conn:
        cur = conn.execute("DELETE FROM resources WHERE id=?", (res_id,))
        return cur.rowcount > 0
