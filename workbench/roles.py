"""人员 / 角色分析器：从三份材料推导「每个人能做什么」并生成每人 Agent 档案。

- 人员 = 业务需求里的人员名单 ∪ 数据库 tasks.assignee 里出现的负责人
- 能力 = 角色声明 ∩ 代码里真实存在的页面/工具 ∩ 数据库真实存在的表
- 输出 = 可持久化的 Person 档案 + 能力矩阵 + 一句话职责总结 + Agent 卡片
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from workbench import dbio, materials, repo
from workbench.db import connection, transaction

ALL_OPS = (
    "read", "create", "complete", "update", "delete",
    "export", "print", "query", "search", "index", "memory",
)
OP_LABELS = {
    "read": "查看", "create": "新建", "complete": "完成", "update": "修改",
    "delete": "删除", "export": "导出", "print": "打印", "query": "查询数据库",
    "search": "检索代码", "index": "重建索引", "memory": "记忆读写",
}

FALLBACK_ROLES = [
    {
        "key": "member", "name": "执行人员",
        "pages": ["todo", "doing", "done", "summary", "code", "people"],
        "tools": ["task_*", "code_read", "code_search", "memory_*", "current_time"],
        "ops": ["read", "create", "complete", "update", "search", "memory"], "scope": "own",
        "description": "内置最小角色：领取并推进自己的任务，可检索代码，看不到他人数据",
    },
    {
        "key": "lead", "name": "项目负责人",
        "pages": ["*"], "tools": ["*"], "ops": ["*"], "scope": "all",
        "description": "内置角色：统筹分工、进度与交付，可进入全部页面、调用全部工具",
    },
    {
        "key": "req_owner", "name": "需求负责人",
        "pages": ["reqs", "plan", "todo", "doing", "done", "summary", "trace",
                  "docs", "discussion", "people", "memory"],
        "tools": ["task_list", "task_create", "task_update", "task_complete", "task_summary",
                  "task_stats", "task_export", "plan_view", "plan_move",
                  "doc_toc", "doc_section", "doc_search", "doc_verify",
                  "memory_remember", "memory_recall", "current_time"],
        "ops": ["read", "create", "update", "complete", "export", "memory"], "scope": "all",
        "description": "内置角色：负责需求收集、拆解、优先级与验收口径；可建任务、调计划、查文档，不改代码、不查业务库",
    },
    {
        "key": "dev_owner", "name": "开发负责人",
        "pages": ["today", "plan", "todo", "doing", "done", "runs", "trace", "code",
                  "docs", "discussion", "audit", "memory", "summary"],
        "tools": ["task_list", "task_create", "task_update", "task_complete", "task_summary",
                  "task_stats", "code_search", "code_read", "code_grep", "code_glob",
                  "code_outline", "code_index", "code_write", "code_patch", "code_mkdir",
                  "code_move", "code_delete", "code_run", "code_writes", "code_revert",
                  "code_spaces", "code_space_use", "code_space_add",
                  "plan_view", "plan_move", "doc_toc", "doc_section", "doc_search",
                  "doc_index", "doc_verify", "db_tables", "memory_remember",
                  "memory_recall", "current_time"],
        "ops": ["read", "create", "complete", "update", "search", "index", "memory", "export"],
        "scope": "team",
        "description": "内置角色：负责技术方案、代码改动与执行台推进；可读写代码空间并回滚，业务库只看表结构",
    },
    {
        "key": "test_owner", "name": "测试负责人",
        "pages": ["todo", "doing", "done", "summary", "stats", "trace", "code",
                  "docs", "discussion", "audit", "memory"],
        "tools": ["task_list", "task_update", "task_complete", "task_summary", "task_stats",
                  "task_export", "code_search", "code_read", "code_grep", "code_glob",
                  "code_outline", "code_writes", "doc_toc", "doc_section", "doc_search",
                  "doc_verify", "plan_view", "memory_remember", "memory_recall", "current_time"],
        "ops": ["read", "update", "complete", "search", "export", "memory"], "scope": "all",
        "description": "内置角色：负责验收口径、缺陷登记与回归验证；只读代码与文档、可更新任务状态，不改代码、不查业务库",
    },
    {
        "key": "analyst", "name": "数据分析师",
        "pages": ["stats", "summary", "done", "database", "audit", "people"],
        "tools": ["task_list", "task_stats", "task_summary", "task_export",
                  "db_*", "code_search", "code_read", "current_time"],
        "ops": ["read", "export", "query"], "scope": "all",
        "description": "内置角色：统计口径、只读查询业务库、导出报表",
    },
    {
        "key": "viewer", "name": "客户观察者",
        "pages": ["done", "summary", "stats", "print", "people"],
        "tools": ["task_list", "task_summary", "task_stats", "task_export", "current_time"],
        "ops": ["read", "export", "print"], "scope": "all",
        "description": "内置角色：只读查看进展、汇总与打印页，不能改动任何数据",
    },
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS people(
  id VARCHAR(40) PRIMARY KEY,
  name VARCHAR(40) UNIQUE NOT NULL,
  role VARCHAR(40) NOT NULL,
  role_name VARCHAR(60) NOT NULL,
  department VARCHAR(60) NOT NULL DEFAULT '',
  duty TEXT NOT NULL,
  summary TEXT NOT NULL,
  scope VARCHAR(16) NOT NULL,
  pages TEXT NOT NULL,
  tools TEXT NOT NULL,
  ops TEXT NOT NULL,
  tables TEXT NOT NULL,
  kpis TEXT NOT NULL,
  sources TEXT NOT NULL,
  agent_card TEXT NOT NULL,
  model_key TEXT NOT NULL DEFAULT '',
  llm_mode TEXT NOT NULL DEFAULT 'inherit',
  enabled INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT 'material',
  custom TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS persona_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  person_id VARCHAR(40) NOT NULL,
  session_id VARCHAR(60) NOT NULL,
  role VARCHAR(16) NOT NULL,
  content TEXT NOT NULL,
  actions TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS analysis_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts VARCHAR(40) NOT NULL,
  people_count INTEGER NOT NULL,
  facts TEXT NOT NULL
);
"""

# 老库补列：门户升级后新增的可配置字段。新库建表时已包含，这里是幂等的。
_EXTRA_COLUMNS = {
    "model_key": "VARCHAR(40) NOT NULL DEFAULT ''",
    "llm_mode": "VARCHAR(16) NOT NULL DEFAULT 'inherit'",
    "enabled": "INTEGER NOT NULL DEFAULT 1",
    "source": "VARCHAR(16) NOT NULL DEFAULT 'material'",
    "custom": "TEXT NOT NULL DEFAULT '{}'",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _load(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return fallback


_ready_gen = -1


def ensure_tables() -> None:
    """进程内只建一次表：远程 MySQL 上每次 executescript + table_info 要 4 次往返。"""
    global _ready_gen
    gen = dbio.generation()
    if _ready_gen == gen:
        return
    conn = connection()
    conn.executescript(_SCHEMA)
    # 老库补列（SQLite / MySQL 都走 table_info + column_ddl）
    cols = {row["name"] for row in conn.table_info("people")}
    for name, ddl in _EXTRA_COLUMNS.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE people ADD COLUMN {name} {dbio.column_ddl(ddl)}")
    conn.commit()
    _ready_gen = gen


def person_id(name: str) -> str:
    return "p" + hashlib.md5(name.encode("utf-8")).hexdigest()[:10]


def _scope_obj(scope: str, name: str) -> dict[str, Any]:
    if scope == "own":
        return {
            "type": "own",
            "filter": f"assignee = '{name}'",
            "label": f"仅本人负责的数据（{name}）",
        }
    if scope == "team":
        return {"type": "team", "filter": f"department = '{name}'", "label": "本部门数据"}
    return {"type": "all", "filter": "无限制", "label": "全部数据"}


def _visible_tables(ops: list[str], pages: list[str], facts: dict[str, Any]) -> list[str]:
    all_tables = [t["name"] for t in facts["database"]["tables"]]
    if "query" in ops or "*" in ops:
        return all_tables
    visible = ["tasks"]
    if "audit" in pages:
        visible.append("audit")
    return visible


def _kpis(name: str, facts: dict[str, Any]) -> dict[str, Any]:
    hit = next((p for p in facts["database"]["people"] if p["name"] == name), None)
    if not hit:
        return {"total": 0, "done": 0, "open": 0, "completion_rate": 0.0, "last_active": "", "tags": []}
    conn = connection()
    tags: dict[str, int] = {}
    for row in conn.execute(
        "SELECT tags FROM tasks WHERE assignee=?", (name,)
    ):
        for tag in _load(row["tags"], []):
            tags[tag] = tags.get(tag, 0) + 1
    total = int(hit["total"] or 0)
    done = int(hit["done"] or 0)
    return {
        "total": total,
        "done": done,
        "open": int(hit["open"] or 0),
        "completion_rate": round(done / total * 100, 1) if total else 0.0,
        "last_active": hit.get("last_active") or "",
        "tags": sorted(tags.items(), key=lambda kv: -kv[1])[:6],
    }


def _summary(p: dict[str, Any]) -> str:
    k = p["kpis"]
    trail = (
        f"名下 {k['total']} 项任务（已完成 {k['done']} / 未完成 {k['open']}，完成率 {k['completion_rate']}%）"
        if k["total"]
        else "暂未分配到任务"
    )
    return (
        f"{p['name']} · {p['department'] or '未分组'} · {p['role_name']}：{p['duty']}。"
        f"{trail}；可进入 {len(p['pages'])} 个页面、调用 {len(p['tools'])} 个工具，"
        f"数据范围为{p['data_scope']['label']}。"
    )


_EXAMPLE_BY_TOOL = {
    "task_list": "列出待办", "task_create": "加个任务：修复登录超时 #后端 高优先级",
    "task_complete": "完成 21，汇总：已修复", "task_summary": "汇总",
    "task_stats": "统计", "task_export": "导出 csv", "db_query": "查数据库 SELECT * FROM tasks LIMIT 5",
    "db_tables": "有哪些表", "code_search": "搜代码 权限判定",
    "code_read": "读文件 workbench/config.py", "code_index": "索引代码空间",
    "task_update": "把 25 改为进行中", "task_delete": "删除任务 99",
}


def _agent_card(p: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    all_tools = {t["name"] for t in facts["code"]["tools"]}
    all_pages = {pg["key"] for pg in facts["pages"] if pg["available"]}
    denied_tools = sorted(all_tools - set(p["tools"]))
    denied_pages = sorted(all_pages - set(p["pages"]))
    examples = [
        _EXAMPLE_BY_TOOL[t] for t in p["tools"] if t in _EXAMPLE_BY_TOOL
    ][:5]
    examples.append("打开统计页")
    can = [
        f"进入 {len(p['pages'])} 个页面：{'、'.join(p['pages'][:6])}{'…' if len(p['pages']) > 6 else ''}",
        f"调用 {len(p['tools'])} 个工具",
        f"执行操作：{'、'.join(OP_LABELS.get(o, o) for o in p['ops'][:8])}",
        f"数据范围：{p['data_scope']['label']}",
    ]
    cannot = []
    if denied_tools:
        cannot.append(f"不可调用：{'、'.join(denied_tools[:6])}{'…' if len(denied_tools) > 6 else ''}")
    if denied_pages:
        cannot.append(f"不可进入：{'、'.join(denied_pages[:6])}{'…' if len(denied_pages) > 6 else ''}")
    if p["data_scope"]["type"] == "own":
        cannot.append("查询自动限定为本人负责的数据，看不到他人任务明细")
    return {
        "name": f"{p['name']}的 Agent",
        "identity": f"{p['role_name']} / {p['department'] or '未分组'} / {p['name']}",
        "mission": p["duty"],
        "can": can,
        "cannot": cannot or ["无额外限制"],
        "examples": examples,
        "tool_count": len(p["tools"]),
        "page_count": len(p["pages"]),
        "denied_tools": denied_tools,
        "denied_pages": denied_pages,
    }


def _build_person(
    name: str, doc: dict[str, Any], role: dict[str, Any], facts: dict[str, Any],
    from_doc: bool, from_db: bool, base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """role 必须是已经解析过的角色（含 resolved_pages / resolved_tools）。

    ``base`` 是库里已有的同名档案：手工配置（模型、开关、自定义字段）要保留，
    否则每次重新分析材料都会把手改的内容冲掉。
    """
    base = base or {}
    custom = _load(base.get("custom"), {}) if base.get("custom") else {}
    pages = sorted(role.get("resolved_pages") or [])
    tools = sorted(role.get("resolved_tools") or [])
    raw_ops = role.get("ops") or ["read"]
    ops = list(ALL_OPS) if "*" in raw_ops else [o for o in raw_ops if o in ALL_OPS]
    scope = custom.get("scope") or role.get("scope", "own")
    tables = _visible_tables(ops, pages, facts)
    kpis = _kpis(name, facts)
    sources: list[str] = []
    if from_doc:
        sources.append("业务需求·人员名单")
    if from_db:
        sources.append("数据库·tasks.assignee")
    if not from_doc and not from_db:
        sources.append("门户·手工新增")
    sources += ["代码空间·页面路由与工具注册表", "业务需求·角色定义", "数据库·表结构"]
    duty = custom.get("duty") or doc.get("duty") or (
        f"由任务数据发现，当前负责 {kpis['total']} 项任务" if from_db else "按角色默认职责执行"
    )
    person: dict[str, Any] = {
        "id": base.get("id") or person_id(name),
        "name": name,
        "role": role["key"],
        "role_name": role["name"],
        "department": custom.get("department") or doc.get("department", ""),
        "duty": duty,
        "scope": scope,
        "data_scope": _scope_obj(scope, name),
        "pages": pages,
        "tools": tools,
        "ops": ops,
        "tables": tables,
        "kpis": kpis,
        "sources": sources,
        "from_doc": from_doc,
        "from_db": from_db,
        "model_key": base.get("model_key") or "",
        "llm_mode": base.get("llm_mode") or "inherit",
        "enabled": int(base.get("enabled", 1) if base else 1),
        "source": base.get("source") or ("manual" if not (from_doc or from_db) else "material"),
        "custom": custom,
        "updated_at": _now(),
    }
    person["summary"] = _summary(person)
    person["agent_card"] = _agent_card(person, facts)
    return person


def _role_map(facts: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """材料里声明的角色 + 兜底角色，全部与真实页面/工具取交集。

    材料缺失时用内置角色兜底，这样门户在零材料状态也能新增人员、算能力矩阵。
    四个负责人（项目 / 需求 / 开发 / 测试）始终可用：材料里同名定义优先，
    没写就用内置定义——换材料后不会因为角色消失而无法给人分配职责。
    """
    roles: dict[str, dict[str, Any]] = {
        r["key"]: dict(r) for r in facts["business"]["roles"]
    }
    if not roles:
        roles = {r["key"]: dict(r) for r in FALLBACK_ROLES}
    builtin = {r["key"]: r for r in FALLBACK_ROLES}
    for key in ("member", "lead", "req_owner", "dev_owner", "test_owner"):
        if key in builtin:
            roles.setdefault(key, dict(builtin[key]))
    for r in roles.values():
        if not r.get("resolved_pages"):
            r["resolved_pages"] = sorted(
                {p["key"] for p in facts["pages"]
                 if materials.match(r["pages"], p["key"]) and p["available"]}
            )
        if not r.get("resolved_tools"):
            r["resolved_tools"] = sorted(
                {t["name"] for t in facts["code"]["tools"] if materials.match(r["tools"], t["name"])}
            )
    return roles


def _insert_person(conn: Any, p: dict[str, Any], ts: str) -> None:
    conn.execute(
        "INSERT INTO people(id,name,role,role_name,department,duty,summary,scope,pages,tools,ops,"
        "tables,kpis,sources,agent_card,model_key,llm_mode,enabled,source,custom,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            p["id"], p["name"], p["role"], p["role_name"], p["department"],
            p["duty"], p["summary"], p["scope"],
            _dump(p["pages"]), _dump(p["tools"]), _dump(p["ops"]),
            _dump(p["tables"]), _dump(p["kpis"]), _dump(p["sources"]),
            _dump(p["agent_card"]), p.get("model_key", ""), p.get("llm_mode", "inherit"),
            int(p.get("enabled", 1)), p.get("source", "material"),
            _dump(p.get("custom") or {}), ts,
        ),
    )


def analyze(force: bool = False) -> dict[str, Any]:
    """重建人员模型。材料变化后调用一次即可，页面与 Agent 全部随之更新。

    合并策略（不会冲掉门户里的手工配置）：
    - 材料 / 数据库里的人：重建能力，保留 model_key、llm_mode、enabled、custom 覆盖
    - 门户手工新增的人：保留，能力按当前角色重新取交集（角色可能变了）
    - 材料里已消失的人：视为停用（enabled=0），不物理删除，避免误删历史配置
    """
    ensure_tables()
    facts = materials.collect()
    roles = _role_map(facts)

    conn = connection()
    prev_rows = [dict(r) for r in conn.execute("SELECT * FROM people").fetchall()]
    prev = {r["name"]: r for r in prev_rows}
    default_role = roles.get("member") or next(iter(roles.values()))

    doc_people = {p["name"]: p for p in facts["business"]["people"]}
    db_people = {p["name"] for p in facts["database"]["people"]}
    warnings: list[str] = list(facts["warnings"])

    targets: dict[str, dict[str, Any]] = {}
    for name in sorted(set(doc_people) | db_people):
        targets[name] = {"doc": doc_people.get(name, {}), "from_doc": name in doc_people,
                         "from_db": name in db_people}
    manual_names: list[str] = []
    for r in prev_rows:
        if (r.get("source") or "material") == "manual" and r["name"] not in targets:
            manual_names.append(r["name"])
            targets[r["name"]] = {"doc": {"name": r["name"]}, "from_doc": False, "from_db": False}

    people: list[dict[str, Any]] = []
    for name, t in targets.items():
        base = prev.get(name)
        custom = _load(base.get("custom"), {}) if base and base.get("custom") else {}
        role_key = custom.get("role") or t["doc"].get("role") or "member"
        role = roles.get(role_key)
        if role is None:
            warnings.append(f"{name} 的角色 {role_key} 未在需求中定义，已按执行人员处理")
            role = default_role
        people.append(_build_person(
            name, t["doc"], role, facts, t["from_doc"], t["from_db"], base=base,
        ))

    # 材料里已经不存在、但之前是材料人的：保留档案但停用
    for r in prev_rows:
        if (r.get("source") or "material") == "manual" or r["name"] in targets:
            continue
        warnings.append(f"{r['name']} 已不在材料里，档案保留但已停用")
        with transaction() as tx:
            tx.execute("UPDATE people SET enabled=0, updated_at=? WHERE id=?", (_now(), r["id"]))

    ts = _now()
    with transaction() as tx:
        tx.execute("DELETE FROM people")
        for p in people:
            _insert_person(tx, p, ts)
        tx.execute(
            "INSERT INTO analysis_runs(ts,people_count,facts) VALUES(?,?,?)",
            (ts, len(people), _dump(facts["summary"])),
        )
    return {
        "ok": True,
        "generated_at": ts,
        "people_count": len(people),
        "manual_kept": len(manual_names),
        "facts": facts["summary"],
        "sources": facts["sources"],
        "warnings": warnings,
        "people": people,
    }


# ---------------------------------------------------------------------------
# 门户：手工新增 / 编辑 / 停用 / 删除
# ---------------------------------------------------------------------------


def _pick_role(role_key: str, facts: dict[str, Any], roles: dict[str, dict[str, Any]]) -> dict[str, Any]:
    role = roles.get(role_key)
    if role is None:
        raise ValueError(f"角色 {role_key} 不存在，可选：{'、'.join(sorted(roles))}")
    return role


def upsert_person(payload: dict[str, Any], pid: str = "") -> dict[str, Any]:
    """门户里新增或编辑一位人员。只改配置，不重建其他人。

    可改字段：name / role / department / duty / scope / model_key / llm_mode /
    enabled / system_prompt（个人补充约定，最长 6000 字）。能力（页面、工具、
    数据表）始终由角色重新取交集，不能手写，否则「门户里点两下就给自己加了
    越权工具」。system_prompt 只是注入提示词的文字，不能改变工具/页面/数据范围。
    """
    from workbench import models

    ensure_tables()
    facts = materials.collect()
    roles = _role_map(facts)
    conn = connection()

    current = None
    if pid:
        row = conn.execute("SELECT * FROM people WHERE id=? OR name=?", (pid, pid)).fetchone()
        if not row:
            raise KeyError("人员不存在")
        current = dict(row)

    name = (payload.get("name") or (current or {}).get("name") or "").strip()[:40]
    if not name:
        raise ValueError("姓名不能为空")
    clash = conn.execute("SELECT id FROM people WHERE name=? AND id<>?", (name, (current or {}).get("id", ""))).fetchone()
    if clash:
        raise ValueError(f"已存在同名人员：{name}")

    role_key = (payload.get("role") or (current or {}).get("role") or "member").strip()
    role = _pick_role(role_key, facts, roles)

    custom = _load((current or {}).get("custom"), {})
    for key in ("department", "duty", "scope", "role", "system_prompt", "feishu_open_id"):
        if key in payload:
            value = (payload.get(key) or "").strip() if isinstance(payload.get(key), str) else payload.get(key)
            # 个人补充约定是纯文字，限长防止把提示词塞爆；留空即清除覆盖。
            if key == "system_prompt" and value:
                value = str(value)[:6000]
            if value:
                custom[key] = value
            else:
                custom.pop(key, None)
    custom["role"] = role_key
    if custom.get("scope") and custom["scope"] not in ("own", "team", "all"):
        raise ValueError("数据范围只能是 own / team / all")

    doc = {
        "name": name,
        "role": role_key,
        "department": custom.get("department") or (current or {}).get("department", ""),
        "duty": custom.get("duty") or (current or {}).get("duty", ""),
    }
    base = {**(current or {}), "custom": _dump(custom)}
    if "model_key" in payload:
        key = (payload.get("model_key") or "").strip()
        if key and models.get_model(key) is None:
            raise ValueError(f"模型 {key} 不存在")
        base["model_key"] = key
    if "llm_mode" in payload:
        mode = (payload.get("llm_mode") or "inherit").strip()
        if mode not in ("inherit", "on", "off"):
            raise ValueError("llm_mode 只能是 inherit / on / off")
        base["llm_mode"] = mode
    if "enabled" in payload:
        base["enabled"] = 1 if payload.get("enabled") else 0

    person = _build_person(
        name, doc, role, facts,
        from_doc="业务需求·人员名单" in (current or {}).get("sources", "[]"),
        from_db="数据库·tasks.assignee" in (current or {}).get("sources", "[]"),
        base=base,
    )
    if not current:
        person["source"] = "manual"
        person["sources"] = ["门户·手工新增"] + [s for s in person["sources"] if s != "门户·手工新增"][-2:]
        person["summary"] = _summary(person)
        person["agent_card"] = _agent_card(person, facts)

    ts = _now()
    with transaction() as tx:
        if current:
            tx.execute(
                "UPDATE people SET name=?,role=?,role_name=?,department=?,duty=?,summary=?,scope=?,"
                "pages=?,tools=?,ops=?,tables=?,kpis=?,sources=?,agent_card=?,model_key=?,llm_mode=?,"
                "enabled=?,custom=?,updated_at=? WHERE id=?",
                (
                    person["name"], person["role"], person["role_name"], person["department"],
                    person["duty"], person["summary"], person["scope"],
                    _dump(person["pages"]), _dump(person["tools"]), _dump(person["ops"]),
                    _dump(person["tables"]), _dump(person["kpis"]), _dump(person["sources"]),
                    _dump(person["agent_card"]), person["model_key"], person["llm_mode"],
                    person["enabled"], _dump(person["custom"]), ts, person["id"],
                ),
            )
        else:
            _insert_person(tx, person, ts)
    return _decode(connection().execute("SELECT * FROM people WHERE id=?", (person["id"],)).fetchone())


def delete_person(pid: str) -> dict[str, Any]:
    """只手工人能删。材料人的名字来自 materials/business.md，删了也会被重建，
    所以改成停用（enabled=0），并在返回值里说清楚。"""
    ensure_tables()
    conn = connection()
    row = conn.execute("SELECT * FROM people WHERE id=? OR name=?", (pid, pid)).fetchone()
    if not row:
        raise KeyError("人员不存在")
    d = _decode(row)
    if (d.get("source") or "material") != "manual":
        with transaction() as tx:
            tx.execute("UPDATE people SET enabled=0, updated_at=? WHERE id=?", (_now(), d["id"]))
        return {
            "ok": True, "action": "disabled", "id": d["id"], "name": d["name"],
            "message": f"{d['name']} 来自材料（业务需求或任务负责人），已停用；"
                       f"重新分析材料不会再自动启用，除非在门户里手动打开。",
        }
    with transaction() as tx:
        tx.execute("DELETE FROM people WHERE id=?", (d["id"],))
    return {"ok": True, "action": "deleted", "id": d["id"], "name": d["name"]}


def _decode(row: Any) -> dict[str, Any]:
    d = dict(row)
    for key, fallback in (
        ("pages", []), ("tools", []), ("ops", []), ("tables", []),
        ("kpis", {}), ("sources", []), ("agent_card", {}), ("custom", {}),
    ):
        d[key] = _load(d.get(key), fallback)
    d["data_scope"] = _scope_obj(d.get("scope", "own"), d.get("name", ""))
    d["from_doc"] = "业务需求·人员名单" in d["sources"]
    d["from_db"] = "数据库·tasks.assignee" in d["sources"]
    d["enabled"] = int(d.get("enabled", 1) or 0) if d.get("enabled") is not None else 1
    d["llm_mode"] = d.get("llm_mode") or "inherit"
    d["model_key"] = d.get("model_key") or ""
    d["source"] = d.get("source") or "material"
    # 飞书用户映射（存在 custom 里，不被材料重分析冲掉）
    d["feishu_open_id"] = str((d.get("custom") or {}).get("feishu_open_id") or "")
    return d


def list_people(refresh_if_empty: bool = False) -> list[dict[str, Any]]:
    """列出人员档案。

    默认**不会**在空表时自动分析：材料是外部输入，分析要显式触发
    （`wb people analyze` 或 `POST /api/people/analyze`），否则清空后
    一打开页面又被示例材料灌回来。
    """
    ensure_tables()
    rows = connection().execute("SELECT * FROM people ORDER BY id").fetchall()
    if not rows and refresh_if_empty:
        analyze()
        rows = connection().execute("SELECT * FROM people ORDER BY id").fetchall()
    return [_decode(r) for r in rows]


def get_person(pid: str) -> dict[str, Any] | None:
    ensure_tables()
    row = connection().execute("SELECT * FROM people WHERE id=? OR name=?", (pid, pid)).fetchone()
    return _decode(row) if row else None


def find_by_name(name: str) -> dict[str, Any] | None:
    """按姓名精确/包含匹配人员（飞书 @ 的人名 → 系统人员）。"""
    name = (name or "").strip()
    if not name:
        return None
    people = list_people()
    for p in people:
        if p["name"] == name:
            return p
    for p in people:
        if name in p["name"] or p["name"] in name:
            return p
    return None


def find_by_feishu(open_id: str) -> dict[str, Any] | None:
    """按飞书 open_id 反查人员（精确匹配 custom.feishu_open_id）。"""
    open_id = (open_id or "").strip()
    if not open_id:
        return None
    for p in list_people():
        if str(p.get("feishu_open_id") or "").strip() == open_id:
            return p
    return None


def people_for_mentions(mentions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把飞书 @ 列表解析成系统人员：先按 open_id 精确匹配，再按姓名匹配。

    同时把新绑定的 open_id 回写到人员档案（只写空位，不覆盖已有绑定）。
    返回去重后的人员列表，顺序与 @ 出现顺序一致。
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    pending: list[tuple[str, str]] = []  # (person_id, open_id)
    for m in mentions or []:
        if not isinstance(m, dict):
            continue
        oid = str((m.get("id") or {}).get("open_id") or "").strip()
        name = str(m.get("name") or "").strip()
        person = find_by_feishu(oid) if oid else None
        if person is None and name:
            person = find_by_name(name)
            if person is not None and oid and not person.get("feishu_open_id"):
                pending.append((person["id"], oid))
        if person is not None and person["id"] not in seen:
            seen.add(person["id"])
            out.append(person)
    for pid, oid in pending:
        try:
            upsert_person({"feishu_open_id": oid}, pid)
        except Exception:
            pass
    return out


def matrix() -> dict[str, Any]:
    """能力矩阵：人 × 页面/操作，供界面表格与打印导出。"""
    people = list_people()
    facts = materials.collect()
    pages = [p for p in facts["pages"] if p["available"]]
    return {
        "generated_at": _now(),
        "pages": [{"key": p["key"], "label": p["label"], "url": p["url"]} for p in pages],
        "ops": [{"key": o, "label": OP_LABELS[o]} for o in ALL_OPS],
        "roles": [
            {"key": r["key"], "name": r["name"], "scope": r["scope"], "description": r["description"]}
            for r in facts["business"]["roles"]
        ],
        "rows": [
            {
                "id": p["id"], "name": p["name"], "role": p["role"],
                "role_name": p["role_name"], "department": p["department"],
                "scope": p["data_scope"]["label"],
                "pages": p["pages"], "ops": p["ops"],
                "tools_count": len(p["tools"]), "summary": p["summary"],
                "enabled": p["enabled"], "model_key": p["model_key"],
                "llm_mode": p["llm_mode"], "source": p["source"],
            }
            for p in people
        ],
        "stats": repo.stats(),
    }


def role_of(name: str) -> str:
    """人员姓名 → 角色 key（enabled=1）；找不到返回空串。

    任务按负责人注入「角色技能」时用（runner._role_skills_recipe）。
    """
    try:
        row = connection().execute(
            "SELECT role FROM people WHERE name=? AND enabled=1 ORDER BY id DESC LIMIT 1",
            ((name or "").strip(),),
        ).fetchone()
        return str(row["role"] or "") if row else ""
    except Exception:
        return ""


def role_options() -> list[dict[str, Any]]:
    """门户新增人员时的角色下拉：带上解析后的能力数量，避免选到空角色。"""
    facts = materials.collect()
    roles = _role_map(facts)
    return [
        {
            "key": r["key"], "name": r["name"], "scope": r.get("scope", "own"),
            "description": r.get("description", ""),
            "pages": len(r.get("resolved_pages") or []),
            "tools": len(r.get("resolved_tools") or []),
            "ops": r.get("ops") or ["read"],
        }
        for r in roles.values()
    ]


def add_message(person_id_: str, session_id: str, role: str, content: str, actions: list[Any] | None = None) -> None:
    ensure_tables()
    with transaction() as conn:
        conn.execute(
            "INSERT INTO persona_messages(person_id,session_id,role,content,actions,created_at) VALUES(?,?,?,?,?,?)",
            (person_id_, session_id, role, content, _dump(actions or []), _now()),
        )


def get_messages(person_id_: str, session_id: str, limit: int = 40) -> list[dict[str, Any]]:
    ensure_tables()
    rows = connection().execute(
        "SELECT * FROM persona_messages WHERE person_id=? AND session_id=? ORDER BY id DESC LIMIT ?",
        (person_id_, session_id, max(1, min(limit, 200))),
    ).fetchall()
    out = []
    for row in reversed(rows):
        d = dict(row)
        d["actions"] = _load(d.get("actions"), [])
        out.append(d)
    return out


def last_analysis() -> dict[str, Any]:
    ensure_tables()
    row = connection().execute("SELECT * FROM analysis_runs ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return {"ts": "", "people_count": 0, "facts": {}}
    return {"ts": row["ts"], "people_count": row["people_count"], "facts": _load(row["facts"], {})}


# ---------------------------------------------------------------------------
# 能力矩阵导出：CSV / Markdown / A4 打印页
# ---------------------------------------------------------------------------


def export_matrix(fmt: str = "csv") -> dict[str, Any]:
    import csv
    import io

    m = matrix()
    pages = m["pages"]
    fmt = (fmt or "csv").lower()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["姓名", "角色", "部门", "数据范围", *[p["label"] for p in pages], "工具数", "职责总结"])
        for r in m["rows"]:
            writer.writerow([
                r["name"], r["role_name"], r["department"], r["scope"],
                *["✓" if p["key"] in r["pages"] else "—" for p in pages],
                r["tools_count"], r["summary"],
            ])
        return {
            "content": "\ufeff" + buf.getvalue(), "mime": "text/csv; charset=utf-8",
            "filename": f"people-matrix-{stamp}.csv", "count": len(m["rows"]),
        }

    if fmt in ("md", "markdown"):
        head = "| 姓名 | 角色 | 数据范围 | " + " | ".join(p["label"] for p in pages) + " |"
        sep = "| --- | --- | --- | " + " | ".join("---" for _ in pages) + " |"
        lines = [f"# 人员能力矩阵（{m['generated_at']}）", "", head, sep]
        for r in m["rows"]:
            cells = " | ".join("✓" if p["key"] in r["pages"] else "—" for p in pages)
            lines.append(f"| {r['name']} | {r['role_name']} | {r['scope']} | {cells} |")
        lines += ["", "## 每个人的职责总结", ""]
        for r in m["rows"]:
            lines.append(f"- **{r['name']}**（{r['role_name']}）：{r['summary']}")
        return {
            "content": "\n".join(lines), "mime": "text/markdown; charset=utf-8",
            "filename": f"people-matrix-{stamp}.md", "count": len(m["rows"]),
        }

    if fmt == "print":
        def esc(v: Any) -> str:
            return str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        ths = "".join(f"<th>{esc(p['label'])}</th>" for p in pages)
        rows = ""
        for r in m["rows"]:
            cells = "".join(
                f'<td class="{"yes" if p["key"] in r["pages"] else "no"}">'
                f'{"✓" if p["key"] in r["pages"] else "—"}</td>'
                for p in pages
            )
            rows += (
                f"<tr><td class='who'>{esc(r['name'])}<small>{esc(r['role_name'])}</small></td>"
                f"<td>{esc(r['department'])}</td><td class='scope'>{esc(r['scope'])}</td>{cells}</tr>"
            )
        cards = "".join(
            f"<div class='card'><h3>{esc(r['name'])} · {esc(r['role_name'])}</h3><p>{esc(r['summary'])}</p></div>"
            for r in m["rows"]
        )
        html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>人员能力矩阵 · 打印排版</title><style>
@page{{size:A4 landscape;margin:12mm}}
*{{box-sizing:border-box}}body{{font-family:"Microsoft YaHei","PingFang SC",sans-serif;color:#1d2733;margin:0;font-size:11px}}
h1{{font-size:20px;margin:0 0 4px}} .sub{{color:#718096;margin-bottom:14px}}
.tbl{{width:100%;border-collapse:collapse;page-break-inside:avoid}}
.tbl th,.tbl td{{border:1px solid #d9e0ea;padding:5px 4px;text-align:center}}
.tbl th{{background:#eef3fb;font-size:10px}} .tbl td.who{{text-align:left;font-weight:600;white-space:nowrap}}
.who small{{display:block;font-weight:400;color:#718096;font-size:9px}}
.scope{{text-align:left;font-size:9px;color:#41506a}} .yes{{color:#1f9254;font-weight:700}} .no{{color:#bcc6d4}}
.cards{{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-top:16px}}
.card{{border:1px solid #e3e8ef;border-radius:6px;padding:8px 10px;page-break-inside:avoid}}
.card h3{{margin:0 0 4px;font-size:12px}} .card p{{margin:0;color:#41506a;line-height:1.5;font-size:10px}}
.foot{{margin-top:14px;color:#718096;font-size:9px;border-top:1px solid #e3e8ef;padding-top:6px}}
@media print{{.noprint{{display:none}}}}
</style></head><body>
<div class="noprint" style="margin-bottom:10px"><button onclick="window.print()" style="padding:7px 14px">打印 / 另存为 PDF</button>
<a href="/people" style="margin-left:10px">返回人员门户</a></div>
<h1>人员能力矩阵</h1><div class="sub">由业务需求 + 代码空间 + 数据库自动生成 · {esc(m['generated_at'])} · 共 {len(m['rows'])} 人 / {len(pages)} 个页面</div>
<table class="tbl"><thead><tr><th>人员</th><th>部门</th><th>数据范围</th>{ths}</tr></thead><tbody>{rows}</tbody></table>
<div class="cards">{cards}</div>
<div class="foot">✓ = 该角色可进入；— = 越权。每次工具调用与页面跳转均写入操作审计。</div>
</body></html>"""
        return {
            "content": html, "mime": "text/html; charset=utf-8",
            "filename": f"people-matrix-{stamp}.html", "count": len(m["rows"]),
        }
    raise ValueError(f"不支持的导出格式：{fmt}（可用 csv / markdown / print）")
