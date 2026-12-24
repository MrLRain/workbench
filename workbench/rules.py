"""组内规则：把「这个 Agent 必须怎么做事」变成可配置、可继承的条目。

三层继承，越靠后优先级越高：

1. ``global``  全员规则（口径统一、必须查工具、不许编造…）
2. ``role``    角色规则（如「项目负责人汇总时先给结论」）
3. ``person``  个人规则（如「我只做后端任务，前端问题转给张三」）

同一层内按 ``priority`` 从大到小拼接。规则是**纯文本约束**，会注入到
人员 Agent 的 System Prompt；它不替代工具白名单与数据范围，那两道是硬闸门。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from workbench import dbio
from workbench.db import connection, transaction

SCOPES = ("global", "role", "person")
SCOPE_LABELS = {"global": "全员", "role": "角色", "person": "本人"}
_DEFAULT_ITEMS = [
    ("global", "", "不许编造", "涉及任务、代码、文档、数据库的事实必须调用工具取真实数据；取不到就说取不到，不要猜。", 90),
    ("global", "", "给出依据", "回答里要带上依据：任务号、文件名、文档标题或 SQL 结果条数。", 70),
    ("role", "lead", "先结论后明细", "汇总类回答先给一句结论和关键数字，再列明细。", 60),
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_rules(
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  scope      VARCHAR(16) NOT NULL,
  target     VARCHAR(64) NOT NULL DEFAULT '',
  title      VARCHAR(60) NOT NULL DEFAULT '',
  content    TEXT NOT NULL,
  enabled    INTEGER NOT NULL DEFAULT 1,
  priority   INTEGER NOT NULL DEFAULT 50,
  created_at VARCHAR(40) NOT NULL,
  updated_at VARCHAR(40) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rules_scope ON agent_rules(scope);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_ready_gen = -1


def ensure_tables() -> None:
    """进程内只建一次表：远程 MySQL 上每次 executescript 都要一次往返。"""
    global _ready_gen
    gen = dbio.generation()
    if _ready_gen == gen:
        return
    conn = connection()
    conn.executescript(_SCHEMA)
    conn.commit()
    _ready_gen = gen


def _from_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["enabled"] = int(d.get("enabled") or 0)
    d["priority"] = int(d.get("priority") or 0)
    d["scope_label"] = SCOPE_LABELS.get(d.get("scope", ""), d.get("scope", ""))
    return d


def _clean(payload: dict[str, Any], partial: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not partial or "scope" in payload:
        scope = (payload.get("scope") or "global").strip()
        if scope not in SCOPES:
            raise ValueError(f"规则范围只能是 {'/'.join(SCOPES)}")
        out["scope"] = scope
    if not partial or "target" in payload:
        target = (payload.get("target") or "").strip()
        if out.get("scope", payload.get("scope")) == "global":
            target = ""
        if out.get("scope", payload.get("scope")) in ("role", "person") and not target:
            raise ValueError("角色规则要填角色 key，个人规则要填人员 ID 或姓名")
        out["target"] = target[:64]
    if not partial or "content" in payload:
        content = (payload.get("content") or "").strip()
        if not content:
            raise ValueError("规则内容不能为空")
        out["content"] = content[:800]
    if not partial or "title" in payload:
        out["title"] = (payload.get("title") or "").strip()[:40]
    if not partial or "enabled" in payload:
        out["enabled"] = 1 if payload.get("enabled", True) else 0
    if not partial or "priority" in payload:
        try:
            out["priority"] = max(0, min(int(payload.get("priority", 50)), 100))
        except (TypeError, ValueError):
            out["priority"] = 50
    return out


def list_rules(scope: str = "", target: str = "", include_disabled: bool = True) -> list[dict[str, Any]]:
    ensure_tables()
    sql = "SELECT * FROM agent_rules WHERE 1=1"
    args: list[Any] = []
    if scope:
        sql += " AND scope=?"
        args.append(scope)
    if target:
        sql += " AND target=?"
        args.append(target)
    if not include_disabled:
        sql += " AND enabled=1"
    sql += " ORDER BY CASE scope WHEN 'global' THEN 0 WHEN 'role' THEN 1 ELSE 2 END, priority DESC, id"
    return [_from_row(r) for r in connection().execute(sql, tuple(args)).fetchall()]


def add_rule(payload: dict[str, Any]) -> dict[str, Any]:
    ensure_tables()
    data = _clean(payload)
    with transaction() as conn:
        conn.execute(
            "INSERT INTO agent_rules(scope,target,title,content,enabled,priority,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (data["scope"], data["target"], data["title"], data["content"],
             data["enabled"], data["priority"], _now(), _now()),
        )
        row = conn.execute("SELECT * FROM agent_rules ORDER BY id DESC LIMIT 1").fetchone()
    return _from_row(row)


def update_rule(rid: int, payload: dict[str, Any]) -> dict[str, Any]:
    ensure_tables()
    conn = connection()
    row = conn.execute("SELECT * FROM agent_rules WHERE id=?", (rid,)).fetchone()
    if not row:
        raise KeyError(f"规则 #{rid} 不存在")
    merged = {**_from_row(row), **payload}
    data = _clean(merged)
    with transaction() as tx:
        tx.execute(
            "UPDATE agent_rules SET scope=?,target=?,title=?,content=?,enabled=?,priority=?,updated_at=? "
            "WHERE id=?",
            (data["scope"], data["target"], data["title"], data["content"],
             data["enabled"], data["priority"], _now(), rid),
        )
    return _from_row(connection().execute("SELECT * FROM agent_rules WHERE id=?", (rid,)).fetchone())


def delete_rule(rid: int) -> dict[str, Any]:
    ensure_tables()
    with transaction() as conn:
        conn.execute("DELETE FROM agent_rules WHERE id=?", (rid,))
    return {"ok": True, "id": rid}


def for_person(person: dict[str, Any]) -> list[dict[str, Any]]:
    """该人员生效的规则：全员 → 角色 → 本人（本人规则 target 支持 ID 或姓名）。"""
    ensure_tables()
    pid = person.get("id", "")
    name = person.get("name", "")
    role = person.get("role", "") or person.get("role_key", "")
    rows = connection().execute(
        "SELECT * FROM agent_rules WHERE enabled=1 AND ("
        " scope='global'"
        " OR (scope='role' AND target=?)"
        " OR (scope='person' AND (target=? OR target=?))"
        ") ORDER BY CASE scope WHEN 'global' THEN 0 WHEN 'role' THEN 1 ELSE 2 END, priority DESC, id",
        (role, pid, name),
    ).fetchall()
    return [_from_row(r) for r in rows]


def render(items: list[dict[str, Any]]) -> str:
    if not items:
        return ""
    lines = []
    for item in items:
        tag = SCOPE_LABELS.get(item["scope"], item["scope"])
        title = f"〔{item['title']}〕" if item.get("title") else ""
        lines.append(f"- [{tag}] {title}{item['content']}")
    return "\n".join(lines)


def global_block() -> str:
    """全员规则渲染成可注入小节（单人对话 / 任务执行用；群聊由 persona 注入三层规则）。"""
    try:
        items = [r for r in list_rules("global", "") if int(r.get("enabled", 1) or 0)]
    except Exception:
        return ""
    lines: list[str] = []
    for r in items[:8]:
        title = str(r.get("title") or "").strip()
        content = str(r.get("content") or "").strip()
        if not (title or content):
            continue
        lines.append(f"- {title}：{content}" if title and content else f"- {title or content}")
    return "## 组内规则（必须遵守）\n" + "\n".join(lines) if lines else ""


def detail(person: dict[str, Any]) -> dict[str, Any]:
    """页面用：生效规则 + 分层明细，方便解释「这条规则从哪继承来的」。"""
    items = for_person(person)
    return {
        "items": items,
        "text": render(items),
        "layers": {
            scope: [i for i in items if i["scope"] == scope] for scope in SCOPES
        },
        "counts": {scope: len([i for i in items if i["scope"] == scope]) for scope in SCOPES},
    }


def seed_defaults() -> int:
    """首次使用插入几条最小规则；用户删完不会反复回来（用设置项标记）。"""
    from workbench import models

    ensure_tables()
    if models.get_setting("rules.seeded", "") == "1":
        return 0
    if connection().execute("SELECT COUNT(*) AS n FROM agent_rules").fetchone()["n"]:
        models.set_setting("rules.seeded", "1")
        return 0
    added = 0
    for scope, target, title, content, priority in _DEFAULT_ITEMS:
        add_rule({
            "scope": scope, "target": target, "title": title,
            "content": content, "priority": priority,
        })
        added += 1
    models.set_setting("rules.seeded", "1")
    return added


def export_text() -> str:
    """整份规则导出成 Markdown，便于组内评审或备份。"""
    items = list_rules()
    lines = ["# 组内 Agent 规则", "", f"导出时间：{_now()}", ""]
    for scope in SCOPES:
        group = [i for i in items if i["scope"] == scope]
        if not group:
            continue
        lines += [f"## {SCOPE_LABELS[scope]}", ""]
        for i in group:
            state = "" if i["enabled"] else "（已停用）"
            target = f" · {i['target']}" if i["target"] else ""
            lines.append(f"- **{i['title'] or '未命名'}**{target}{state}：{i['content']}")
        lines.append("")
    return "\n".join(lines)
