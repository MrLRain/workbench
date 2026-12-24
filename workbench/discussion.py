"""分角色群讨论：多个人员 Agent 各绑不同模型，在同一群里轮流发言。

群 = discussions（话题 / 主持人 / 模式 / 轮次上限 / 无限聊开关）
成员 = discussion_members（人员 ID + 发言顺序 + 姓名快照）
消息 = discussion_messages（id 自增，前端用 after 增量拉）
运行 = discussion_runs（群里发起的任务执行，跟踪 run 与回帖）

这一层只做编排，不新增任何工具或权限：每轮按 turn_order 调
``persona.agent_for(pid).handle()``，群历史经 ``extra_context`` 注入，
发言者仍走自己的工具白名单、数据范围与三级规则。模型由
``people.model_key`` 决定，因此「不同角色不同模型」天然成立。

无限聊（unlimited=1）：忽略轮次上限，不因 {{done}} 自动关群；每轮照常
主持人总结，主持人在总结里自主判断要不要落任务（{{tasks:[...]}}），
系统据此建任务/子任务并把任务卡贴在群里，任务可直接在群里发起执行，
执行结束把「简要过程 + 交付摘要 + 关键节点」回帖成一条 run 消息。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

from workbench import dbio, models, persona, repo, roles, subtasks
from workbench.db import connection, transaction

MODES = ("round_robin", "host_picks", "free")
MODE_LABELS = {
    "round_robin": "轮流发言",
    "host_picks": "主持人点名",
    "free": "自由发言",
}
KINDS = (
    "speech", "host", "reply", "personal", "pass", "summary",
    "system", "mediation", "verdict", "user", "thinking", "task", "run",
    "review",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS discussions(
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  topic         TEXT NOT NULL,
  host_pid      VARCHAR(40) NOT NULL DEFAULT '',
  mode          VARCHAR(16) NOT NULL DEFAULT 'round_robin',
  max_rounds    INTEGER NOT NULL DEFAULT 3,
  current_round INTEGER NOT NULL DEFAULT 0,
  status        VARCHAR(16) NOT NULL DEFAULT 'open',
  task_id       INTEGER NOT NULL DEFAULT 0,
  unlimited     INTEGER NOT NULL DEFAULT 0,
  pinned        TEXT,
  created_at    VARCHAR(40) NOT NULL,
  updated_at    VARCHAR(40) NOT NULL
);
CREATE TABLE IF NOT EXISTS discussion_runs(
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  discussion_id      INTEGER NOT NULL,
  task_id            INTEGER NOT NULL,
  run_id             INTEGER NOT NULL,
  message_id         INTEGER NOT NULL DEFAULT 0,
  summary_message_id INTEGER NOT NULL DEFAULT 0,
  created_at         VARCHAR(40) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disc_runs ON discussion_runs(discussion_id, id);
CREATE TABLE IF NOT EXISTS discussion_members(
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  discussion_id INTEGER NOT NULL,
  person_id     VARCHAR(40) NOT NULL,
  name          VARCHAR(40) NOT NULL,
  role_name     VARCHAR(60) NOT NULL DEFAULT '',
  turn_order    INTEGER NOT NULL DEFAULT 0,
  created_at    VARCHAR(40) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disc_members ON discussion_members(discussion_id, turn_order);
CREATE TABLE IF NOT EXISTS discussion_messages(
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  discussion_id INTEGER NOT NULL,
  round         INTEGER NOT NULL DEFAULT 0,
  person_id     VARCHAR(40) NOT NULL DEFAULT '',
  speaker       VARCHAR(40) NOT NULL DEFAULT '',
  role_name     VARCHAR(60) NOT NULL DEFAULT '',
  model         VARCHAR(80) NOT NULL DEFAULT '',
  kind          VARCHAR(16) NOT NULL DEFAULT 'speech',
  content       TEXT NOT NULL,
  payload       TEXT NOT NULL DEFAULT '',
  created_at    VARCHAR(40) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disc_msgs ON discussion_messages(discussion_id, id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_ready_gen = -1


def ensure_tables() -> None:
    """进程内只建一次表：远程 MySQL 上 executescript 要多次往返。"""
    global _ready_gen
    gen = dbio.generation()
    if _ready_gen == gen:
        return
    conn = connection()
    conn.executescript(_SCHEMA)
    # 老库补列：调解卡 / 裁决的结构化内容存在这里
    cols = {row["name"] for row in conn.table_info("discussion_messages")}
    if "payload" not in cols:
        kind = "LONGTEXT" if conn.backend == "mysql" else "TEXT"
        conn.execute(f"ALTER TABLE discussion_messages ADD COLUMN payload {kind}")
    # 老库补列：群关联任务（讨论组细化任务 → 自动拆子任务）
    dcols = {row["name"] for row in conn.table_info("discussions")}
    if "task_id" not in dcols:
        conn.execute(f"ALTER TABLE discussions ADD COLUMN task_id {dbio.column_ddl('INTEGER NOT NULL DEFAULT 0')}")
    if "unlimited" not in dcols:
        conn.execute(f"ALTER TABLE discussions ADD COLUMN unlimited {dbio.column_ddl('INTEGER NOT NULL DEFAULT 0')}")
    # 老库补列：点名圈人（被 @ 的成员 person_id 列表，JSON；消费后清空）
    if "pinned" not in dcols:
        kind = "LONGTEXT" if conn.backend == "mysql" else "TEXT"
        # MySQL 的 TEXT/LONGTEXT 不能有默认值：先加可空列，再回填空串
        conn.execute(f"ALTER TABLE discussions ADD COLUMN pinned {kind}")
        conn.execute("UPDATE discussions SET pinned='' WHERE pinned IS NULL")
    conn.commit()
    _ready_gen = gen


def _group(row: Any) -> dict[str, Any]:
    d = dict(row)
    for key in ("id", "max_rounds", "current_round", "task_id", "unlimited"):
        d[key] = int(d.get(key) or 0)
    d["unlimited"] = bool(d["unlimited"])
    d["mode_label"] = MODE_LABELS.get(d.get("mode", ""), d.get("mode", ""))
    try:
        d["pinned"] = json.loads(d["pinned"]) if d.get("pinned") else []
    except (ValueError, TypeError):
        d["pinned"] = []
    return d


def _message(row: Any) -> dict[str, Any]:
    d = dict(row)
    for key in ("id", "discussion_id", "round"):
        d[key] = int(d.get(key) or 0)
    raw = d.pop("payload", "")
    try:
        d["payload"] = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        d["payload"] = None
    return d


# ---------------------------------------------------------------------------
# 群与成员管理
# ---------------------------------------------------------------------------


def create_group(payload: dict[str, Any]) -> dict[str, Any]:
    """建群：成员至少 2 人，主持人必须在成员里。

    单群约束：系统只允许一个讨论群。若已存在群，直接复用最近的一个，
    不再新建——避免多群切换、重复建群，也绕开建群入口偶发卡住的问题。
    """
    ensure_tables()
    existing = list_groups()
    if existing:
        return existing[0]
    topic = (payload.get("topic") or "").strip()[:500] or "新讨论"
    mode = (payload.get("mode") or "round_robin").strip()
    if mode not in MODES:
        raise ValueError(f"讨论模式只能是 {'/'.join(MODES)}")
    try:
        rounds_want = int(payload.get("max_rounds") if payload.get("max_rounds") not in (None, "") else 3)
    except (TypeError, ValueError):
        rounds_want = 3
    # 无限聊：显式开关或轮次填 0 都视为不限轮次；max_rounds 存 0 给前端显示 ∞
    unlimited = bool(payload.get("unlimited")) or rounds_want <= 0
    max_rounds = 0 if unlimited else max(1, min(rounds_want, 20))
    pids = list(dict.fromkeys(str(x) for x in (payload.get("members") or []) if x))
    if len(pids) < 2:
        raise ValueError("群讨论至少需要 2 位成员")
    people = {p["id"]: p for p in roles.list_people()}
    missing = [pid for pid in pids if pid not in people]
    if missing:
        raise ValueError("有成员不存在，请重新分析材料或新增人员")
    host_pid = str(payload.get("host_pid") or pids[0])
    if host_pid not in pids:
        raise ValueError("主持人必须在群成员里")
    task_id = int(payload.get("task_id") or 0)
    ts = _now()
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO discussions(topic,host_pid,mode,max_rounds,current_round,status,task_id,unlimited,created_at,updated_at) "
            "VALUES(?,?,?,?,0,'open',?,?,?,?)",
            (topic, host_pid, mode, max_rounds, task_id, int(unlimited), ts, ts),
        )
        gid = int(cur.lastrowid or 0)
        for order, pid in enumerate(pids):
            p = people[pid]
            conn.execute(
                "INSERT INTO discussion_members(discussion_id,person_id,name,role_name,turn_order,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (gid, pid, p["name"], p.get("role_name", ""), order, ts),
            )
    return _group(connection().execute("SELECT * FROM discussions WHERE id=?", (gid,)).fetchone())


def ensure_default_group() -> dict[str, Any]:
    """确保存在唯一讨论群：已有则复用最早的一个，否则用全部启用成员自动建一个（无限聊、轮流发言）。

    前端两个页面进入时都调它，不再需要用户手动建群。成员不足 2 人时抛 ValueError。
    """
    groups = list_groups()
    if groups:
        return groups[-1]  # list_groups 按 id 倒序，取最早建的那一群
    people = [p for p in roles.list_people() if p.get("enabled", 1)]
    if len(people) < 2:
        raise ValueError("至少需要 2 位启用成员才能建群，请先到「人员 Agent」门户分析材料或手工新增")
    host = next((p for p in people if p.get("role") == "lead"), people[0])
    return create_group({
        "topic": "团队讨论",
        "members": [p["id"] for p in people],
        "host_pid": host["id"],
        "mode": "round_robin",
        "max_rounds": 0,
        "unlimited": True,
    })


def list_groups() -> list[dict[str, Any]]:
    ensure_tables()
    rows = connection().execute(
        "SELECT d.*, (SELECT COUNT(*) FROM discussion_members m WHERE m.discussion_id=d.id) AS member_count, "
        "(SELECT COUNT(*) FROM discussion_messages x WHERE x.discussion_id=d.id) AS message_count, "
        "(SELECT COUNT(*) FROM discussion_runs r WHERE r.discussion_id=d.id) AS run_count "
        "FROM discussions d ORDER BY d.id DESC LIMIT 100"
    ).fetchall()
    out = []
    for row in rows:
        d = _group(row)
        d["member_count"] = int(d.get("member_count") or 0)
        d["message_count"] = int(d.get("message_count") or 0)
        d["run_count"] = int(d.get("run_count") or 0)
        out.append(d)
    return out


def get_group(gid: int) -> dict[str, Any] | None:
    ensure_tables()
    row = connection().execute("SELECT * FROM discussions WHERE id=?", (gid,)).fetchone()
    return _group(row) if row else None


def latest_open_group() -> dict[str, Any] | None:
    """最近一个进行中的群（IM 指令不指定群号时定位用）。"""
    ensure_tables()
    row = connection().execute(
        "SELECT * FROM discussions WHERE status='open' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    return _group(row) if row else None


def update_group(gid: int, payload: dict[str, Any]) -> dict[str, Any]:
    """只改状态 / 轮次上限 / 无限聊 / 模式 / 关联任务，成员不能中途改（发言顺序要稳定）。"""
    ensure_tables()
    group = get_group(gid)
    if group is None:
        raise KeyError(gid)
    fields: dict[str, Any] = {}
    status = str(payload.get("status") or "").strip()
    if status:
        if status not in ("open", "closed"):
            raise ValueError("状态只能是 open / closed")
        fields["status"] = status
    if "topic" in payload:
        topic = str(payload.get("topic") or "").strip()[:500]
        if not topic:
            raise ValueError("话题不能为空")
        fields["topic"] = topic
    unlimited = bool(group.get("unlimited"))
    if "unlimited" in payload:
        unlimited = bool(payload["unlimited"])
        fields["unlimited"] = int(unlimited)
    if "max_rounds" in payload:
        try:
            rounds_want = int(payload["max_rounds"] or 0)
        except (TypeError, ValueError):
            raise ValueError("轮次上限必须是数字")
        if unlimited or rounds_want <= 0:
            fields["unlimited"] = 1
            fields["max_rounds"] = 0
        else:
            fields["max_rounds"] = max(int(group["current_round"]), min(rounds_want, 20))
    # 从无限聊切回有限：给一个能继续推进的上限，避免下一轮立刻触发收口
    if "unlimited" in payload and not unlimited and not fields.get("max_rounds"):
        fields["max_rounds"] = max(int(group["current_round"]) + 3, 3)
    if "mode" in payload:
        mode = str(payload["mode"]).strip()
        if mode not in MODES:
            raise ValueError(f"讨论模式只能是 {'/'.join(MODES)}")
        fields["mode"] = mode
    if "task_id" in payload:
        try:
            tid = int(payload.get("task_id") or 0)
        except (TypeError, ValueError):
            raise ValueError("task_id 必须是数字")
        if tid:
            try:
                repo.get_task(tid)
            except KeyError as exc:
                raise ValueError(f"关联任务 #{tid} 不存在") from exc
        fields["task_id"] = tid
    if fields:
        fields["updated_at"] = _now()
        sql = "UPDATE discussions SET " + ",".join(f"{k}=?" for k in fields) + " WHERE id=?"
        with transaction() as conn:
            conn.execute(sql, (*fields.values(), gid))
    return get_group(gid)


def delete_group(gid: int) -> bool:
    ensure_tables()
    with transaction() as conn:
        conn.execute("DELETE FROM discussion_messages WHERE discussion_id=?", (gid,))
        conn.execute("DELETE FROM discussion_members WHERE discussion_id=?", (gid,))
        conn.execute("DELETE FROM discussion_runs WHERE discussion_id=?", (gid,))
        conn.execute("DELETE FROM discussions WHERE id=?", (gid,))
    return True


def list_members(gid: int) -> list[dict[str, Any]]:
    """成员带当前模型与可用状态，前端直接显示「谁 + 用哪个模型」。"""
    ensure_tables()
    rows = connection().execute(
        "SELECT * FROM discussion_members WHERE discussion_id=? ORDER BY turn_order,id", (gid,)
    ).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        d["turn_order"] = int(d.get("turn_order") or 0)
        person = roles.get_person(d["person_id"])
        cfg = models.resolve((person or {}).get("model_key") or "")
        d["model"] = cfg.get("model", "")
        d["model_key"] = cfg.get("key", "")
        d["model_ready"] = bool(cfg.get("ready"))
        d["enabled"] = bool((person or {}).get("enabled", 1))
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# 消息流
# ---------------------------------------------------------------------------


def messages(gid: int, after: int = 0, limit: int = 100) -> list[dict[str, Any]]:
    """按 id 增量拉取；after 是上次拿到的最大 id。"""
    ensure_tables()
    rows = connection().execute(
        "SELECT * FROM discussion_messages WHERE discussion_id=? AND id>? ORDER BY id ASC LIMIT ?",
        (gid, max(0, int(after or 0)), max(1, min(int(limit or 100), 300))),
    ).fetchall()
    return [_message(r) for r in rows]


def append(
    gid: int, round_: int, person_id: str, kind: str, content: str,
    speaker: str = "", role_name: str = "", model: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ensure_tables()
    if kind not in KINDS:
        raise ValueError(f"消息类型只能是 {'/'.join(KINDS)}")
    raw = json.dumps(payload, ensure_ascii=False) if payload else ""
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO discussion_messages(discussion_id,round,person_id,speaker,role_name,model,kind,content,payload,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (gid, int(round_), person_id, speaker[:40], role_name[:60], model[:80], kind, content, raw, _now()),
        )
        mid = int(cur.lastrowid or 0)
        conn.execute("UPDATE discussions SET updated_at=? WHERE id=?", (_now(), gid))
    return _message(connection().execute("SELECT * FROM discussion_messages WHERE id=?", (mid,)).fetchone())


def append_thinking(
    gid: int, round_: int, member: dict[str, Any], hint: str = "",
) -> dict[str, Any]:
    """发言前落一条 thinking 进展消息，前端轮询即时显示「正在思考…」。

    发言完成后由 complete_message 复用同一行更新为正式发言，历史不冗余。
    """
    return append(
        gid, round_, member["person_id"], "thinking", "正在思考…",
        member["name"], member.get("role_name", ""), member.get("model", ""),
        {"status": "running", "hint": hint[:500]},
    )


def complete_message(
    gid: int, mid: int, kind: str, content: str, model: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把 thinking 消息更新为正式发言，附上思索过程（工具调用轨迹等）。"""
    raw = json.dumps(payload, ensure_ascii=False) if payload else ""
    with transaction() as conn:
        conn.execute(
            "UPDATE discussion_messages SET kind=?,content=?,model=?,payload=? WHERE id=?",
            (kind, content, model[:80], raw, mid),
        )
        conn.execute("UPDATE discussions SET updated_at=? WHERE id=?", (_now(), gid))
    return _message(connection().execute("SELECT * FROM discussion_messages WHERE id=?", (mid,)).fetchone())


def _fail_reason(result: dict[str, Any]) -> str:
    """从 handle 结果里提炼失败原因，让用户看到为何没发言。"""
    if not result:
        return "Agent 不可用或被停用"
    err = str(result.get("error") or "")
    if err:
        return err[-180:]
    llm = result.get("llm") or {}
    if llm.get("enabled") and not llm.get("ready"):
        return f"模型不可用：{llm.get('why') or '未配置'}"
    reply = str(result.get("reply") or "")
    if "Network error" in reply or "Connection error" in reply:
        return "网络连接失败（模型接口连不上）"
    return str(result.get("mode") or "未知原因")


def _trace_from(result: dict[str, Any], reply: str = "") -> dict[str, Any]:
    """从 agent.handle 结果里提炼可展示的思索过程。

    needs_attention：模型报错/降级/网络失败时置位，前端据此显示「待人工介入」，
    但讨论不中断——其他成员照常发言。
    """
    actions = result.get("actions") or []
    trace = [
        {
            "tool": a.get("tool", ""),
            "ok": bool(a.get("ok")),
            "denied": bool(a.get("denied")),
            "output": str(a.get("output") or "")[:300],
        }
        for a in actions[:12]
    ]
    err = str(result.get("error") or "")
    mode = str(result.get("mode") or "")
    llm = result.get("llm") or {}
    run_hint = any(k in reply for k in ("[运行提示]", "Network error", "Connection error", "模型调用失败"))
    attention = bool(err) or mode == "rules-fallback" or run_hint \
        or (bool(llm.get("enabled")) and not llm.get("ready"))
    # 具体原因：优先用显式 error，其次从运行提示提炼，再看模型就绪状态
    reason = err[:300]
    if not reason and ("Network error" in reply or "Connection error" in reply):
        reason = "网络连接失败（模型接口连不上）"
    if not reason and llm.get("enabled") and not llm.get("ready"):
        reason = f"模型不可用：{llm.get('why') or '未配置'}"
    if not reason and mode == "rules-fallback":
        reason = "模型调用失败，已降级离线规则"
    if not reason and attention:
        reason = "模型返回异常（详见思考过程）"
    return {
        "status": "done",
        "mode": mode,
        "error": err[:300],
        "reason": reason,
        "llm": llm,
        "tools": trace,
        "tool_count": len(actions),
        "needs_attention": attention,
    }


def post_topic(gid: int, content: str, pinned: list[str] | None = None) -> dict[str, Any]:
    """群内输入话题/插话：作为一条 user 消息落库，并同步刷新群话题与更新时间。

    user 消息会进 transcript 和轮中插话注入：讨论运行期间发的消息，
    下一位发言者和主持人圈人判断都能即时看到（输入框拨乱反正的通道）。
    话题同时写入群表 topic，让下一轮 run_round 的 hint 以最新话题为准。

    pinned 是被 @ 点名的成员 person_id 列表：存到群表，下一轮 run_round 只让这些人
    发言并在消费后清空（不跨轮重复圈人）。
    """
    group = get_group(gid)
    if group is None:
        raise KeyError(gid)
    text = (content or "").strip()[:1000]
    if not text:
        raise ValueError("话题内容不能为空")
    # 校验点名成员确实在本群里
    if pinned:
        member_ids = {m["person_id"] for m in list_members(gid)}
        pinned = [pid for pid in dict.fromkeys(pinned) if pid in member_ids][:20]
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO discussion_messages(discussion_id,round,person_id,speaker,role_name,model,kind,content,payload,created_at) "
            "VALUES(?,?,?,?,?,?,'user',?,?,?)",
            (gid, int(group["current_round"]), "", "我", "发起人", "",
             text, json.dumps({"pinned": pinned}, ensure_ascii=False) if pinned else "", _now()),
        )
        mid = int(cur.lastrowid or 0)
        if pinned:
            conn.execute(
                "UPDATE discussions SET topic=?,pinned=?,updated_at=? WHERE id=?",
                (text[:500], json.dumps(pinned, ensure_ascii=False), _now(), gid),
            )
        else:
            conn.execute(
                "UPDATE discussions SET topic=?,updated_at=? WHERE id=?", (text[:500], _now(), gid)
            )
    return _message(connection().execute("SELECT * FROM discussion_messages WHERE id=?", (mid,)).fetchone())


def set_pinned(gid: int, pinned: list[str]) -> dict[str, Any]:
    """设置/清空群的点名成员（清空传 []）。"""
    with transaction() as conn:
        conn.execute("UPDATE discussions SET pinned=?,updated_at=? WHERE id=?",
                     (json.dumps(pinned or [], ensure_ascii=False), _now(), gid))
    return get_group(gid) or {}


def transcript(gid: int, limit: int = 30) -> str:
    """群历史：给后续发言者看的上下文，取实际发言与发起人插话，不含弃权与系统提示。"""
    ensure_tables()
    rows = connection().execute(
        "SELECT speaker,role_name,model,kind,content FROM discussion_messages "
        "WHERE discussion_id=? AND kind IN ('speech','host','reply','personal','summary','user','task','run') "
        "ORDER BY id DESC LIMIT ?",
        (gid, max(1, min(int(limit), 60))),
    ).fetchall()
    lines = []
    for row in reversed(rows):
        who = row["speaker"] or "主持人"
        bits = [x for x in (row["role_name"], row["model"]) if x]
        label = f"{who}（{'·'.join(bits)}）" if bits else who
        text = str(row["content"] or "").replace("\n", " ")
        lines.append(f"- {label}：{text[:600]}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 轮次调度
# ---------------------------------------------------------------------------

_locks: dict[int, asyncio.Lock] = {}


def _lock_for(gid: int) -> asyncio.Lock:
    return _locks.setdefault(gid, asyncio.Lock())


def _max_message_id(gid: int) -> int:
    row = connection().execute(
        "SELECT COALESCE(MAX(id),0) AS m FROM discussion_messages WHERE discussion_id=?", (gid,)
    ).fetchone()
    return int(row["m"])


def _user_notes_since(gid: int, since_id: int) -> list[str]:
    """讨论运行期间发起人插入的消息：每句发言前现查现用，实现输入框拨乱反正。"""
    rows = connection().execute(
        "SELECT content FROM discussion_messages "
        "WHERE discussion_id=? AND kind='user' AND id>? ORDER BY id",
        (gid, int(since_id)),
    ).fetchall()
    return [str(r["content"] or "").strip()[:400] for r in rows if str(r["content"] or "").strip()]


def _interrupt_hint(notes: list[str]) -> str:
    notes = [n for n in (notes or []) if n][-3:]
    if not notes:
        return ""
    return (
        "\n\n【发起人插话】发起人在讨论进行中插入了新指示，请优先响应、必要时调整输出方向：\n- "
        + "\n- ".join(notes)
    )


_NEXT = re.compile(r"\{\{next:([^}]+)\}\}")
# 标记必须在末尾才算数，避免正文里提到示例就被误判
_PASS = re.compile(r"\{\{pass\}\}\s*$")
_DONE = re.compile(r"\{\{done\}\}\s*$")
# 组内追问：{{ask:姓名：具体问题}}，也会被 {{ask:姓名|问题}} 识别
_ASK = re.compile(r"\{\{ask:([^}]+)\}\}")
# 主持人总结时输出的结构化子任务清单：{{subtasks:[{...},...]}}，贪婪吃到最后一个 }}
_SUBTASKS_TAG = re.compile(r"\{\{subtasks:(.*)\}\}", re.S)
# 无限聊中主持人自主判断是否落任务：{{tasks:{"reason":"...","tasks":[{title,...}]}}}
_TASKS_TAG = re.compile(r"\{\{tasks:(.*)\}\}", re.S)


def _clean_markup(text: str) -> str:
    text = _ASK.sub(lambda m: "（向" + m.group(1).strip() + "追问）", text or "")
    text = _DONE.sub("", _PASS.sub("", _NEXT.sub("", text)))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _find_member(token: str, members: list[dict[str, Any]]) -> dict[str, Any] | None:
    token = (token or "").strip()
    for m in members:
        if token in (m["name"], m["person_id"]):
            return m
    for m in members:
        if token and (token in m["name"] or m["name"] in token):
            return m
    return None


def _parse_asks(
    reply: str, members: list[dict[str, Any]], asker: dict[str, Any],
) -> list[tuple[dict[str, Any], str, dict[str, Any]]]:
    """从发言里解析点名追问，返回（被问成员, 问题, 提问人）。"""
    out: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    for raw in _ASK.findall(reply or ""):
        parts = re.split(r"[：:|]", raw.strip(), maxsplit=1)
        target = _find_member(parts[0], members)
        if target is None or target["person_id"] == asker["person_id"]:
            continue
        question = parts[1].strip() if len(parts) > 1 else "请补充你的观点和职责边界"
        out.append((target, question[:500], asker))
    return out


def _clean_subtasks(text: str) -> str:
    """把 {{subtasks:...}} / {{tasks:...}} 与收口/发言标记从正文里剥离，返回干净正文。"""
    text = _TASKS_TAG.sub("", _SUBTASKS_TAG.sub("", text))
    text = _DONE.sub("", _PASS.sub("", _NEXT.sub("", text)))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _parse_subtasks(text: str) -> list[dict[str, Any]]:
    """解析主持人输出的子任务清单，宽松容错，返回干净的子任务 dict 列表。"""
    found = _SUBTASKS_TAG.search(text or "")
    raw = found.group(1) if found else (text or "")
    raw = re.sub(r"^\s*```(?:json)?|```\s*$", "", raw.strip(), flags=re.M).strip()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if isinstance(data, dict):
        data = data.get("subtasks") or data.get("items") or []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "").strip()
        if not title:
            continue
        priority = str(item.get("priority") or "medium")
        if priority not in subtasks.PRIORITIES:
            priority = "medium"
        out.append({
            "title": title[:300],
            "note": str(item.get("note") or item.get("description") or "")[:2000],
            "priority": priority,
            "assignee": str(item.get("assignee") or item.get("owner") or "")[:40],
        })
    return out


def _parse_task_intent(text: str) -> dict[str, Any] | None:
    """解析主持人自主落任务的标记，宽松容错。

    支持 ``{{tasks:{"reason":"...","tasks":[...]}}}``、裸 JSON 数组，
    以及模型把 ``reason`` 写成 ``why`` / ``tasks`` 写成 ``items`` 的变体。
    """
    found = _TASKS_TAG.search(text or "")
    if found is None:
        return None
    raw = found.group(1).strip()
    raw = re.sub(r"^\s*```(?:json)?|```\s*$", "", raw, flags=re.M).strip()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if isinstance(data, list):
        data = {"tasks": data}
    if not isinstance(data, dict):
        return None
    items = data.get("tasks") or data.get("items") or []
    if not isinstance(items, list):
        return None
    plan = _parse_subtasks(json.dumps(items, ensure_ascii=False))
    if not plan:
        return None
    return {
        "reason": str(data.get("reason") or data.get("why") or "")[:500],
        "tasks": plan,
    }


def _task_signature(plan: list[dict[str, Any]]) -> str:
    """任务意图指纹：同一批任务反复出现时不重复建/重拆，避免刷屏。"""
    import hashlib

    raw = json.dumps(
        [{"title": t["title"], "note": t.get("note", ""), "priority": t.get("priority", "")} for t in plan],
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]


def _last_task_payload(gid: int) -> dict[str, Any] | None:
    row = connection().execute(
        "SELECT payload FROM discussion_messages WHERE discussion_id=? AND kind='task' "
        "ORDER BY id DESC LIMIT 1", (int(gid),)
    ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row["payload"]) if row["payload"] else None
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _context_block(gid: int) -> str:
    history = transcript(gid)
    if not history:
        return ""
    return (
        "\n\n--- 群内其他成员已有的发言（仅供参考，不要重复，从你的角色给出增量意见）---\n"
        + history
        + "\n--- 发言结束 ---"
    )


async def _speak(gid: int, member: dict[str, Any], round_: int, hint: str) -> tuple[str, dict[str, Any]]:
    """让一位成员发言，返回（原文, handle 结果）。模型与权限都由 agent 自己决定。"""
    agent = await asyncio.to_thread(persona.agent_for, member["person_id"])
    person = await asyncio.to_thread(roles.get_person, member["person_id"])
    if agent is None or not int((person or {}).get("enabled", 1)):
        return "", {}
    context = await asyncio.to_thread(_context_block, gid)
    # 群历史走 extra_context：模型能读到，离线规则路径不会被误判成工具指令
    result = await agent.handle(
        hint, session_id=f"group:{gid}", extra_context=context, discussion=True
    )
    reply = str(result.get("reply") or "")
    if reply and _looks_like_model_error(reply):
        result = dict(result)
        result["error"] = "模型或代理返回错误文本，已按发言失败处理"
        return "", result
    return reply, result


def _resolve_next(reply: str, members: list[dict[str, Any]], current: dict[str, Any]) -> str:
    """主持人点名：解析 {{next:姓名}} 或 {{next:序号}}，解析不到就按顺序。"""
    found = _NEXT.search(reply or "")
    if not found:
        return ""
    token = found.group(1).strip()
    if token.isdigit():
        idx = int(token) - 1
        return members[idx]["person_id"] if 0 <= idx < len(members) else ""
    for m in members:
        if m["name"] == token or m["person_id"] == token:
            return m["person_id"]
    for m in members:
        if token in m["name"] or m["name"] in token:
            return m["person_id"]
    return ""


def _resolve_next_all(reply: str, members: list[dict[str, Any]], current: dict[str, Any]) -> list[str]:
    """主持人圈人：解析所有 {{next:姓名}}（可一次点多人），按出现顺序去重返回 person_id。"""
    out: list[str] = []
    for found in _NEXT.finditer(reply or ""):
        token = found.group(1).strip()
        pid = ""
        if token.isdigit():
            idx = int(token) - 1
            pid = members[idx]["person_id"] if 0 <= idx < len(members) else ""
        else:
            for m in members:
                if m["name"] == token or m["person_id"] == token:
                    pid = m["person_id"]
                    break
            if not pid:
                for m in members:
                    if token in m["name"] or m["name"] in token:
                        pid = m["person_id"]
                        break
        if pid and pid != current["person_id"] and pid not in out:
            out.append(pid)
    return out


def _set_round(gid: int, round_: int) -> None:
    with transaction() as conn:
        conn.execute(
            "UPDATE discussions SET current_round=?,updated_at=? WHERE id=?", (round_, _now(), gid)
        )


def _close(gid: int) -> None:
    with transaction() as conn:
        conn.execute("UPDATE discussions SET status='closed',updated_at=? WHERE id=?", (_now(), gid))


async def run_round(gid: int, focus: str = "") -> dict[str, Any]:
    """推进一轮。同一群串行，避免多人同时点「推进」造成重复发言。

    focus 是本轮特别要求（如方案细化的粒度约束），注入每个发言与总结的提示词。
    """
    ensure_tables()
    async with _lock_for(gid):
        return await _run_round_locked(gid, focus)


async def _run_round_locked(gid: int, focus: str = "") -> dict[str, Any]:
    """run_round 的主体：调用方必须已持有群锁（refine 复用，锁不可重入）。"""
    group = await asyncio.to_thread(get_group, gid)
    if group is None:
        raise KeyError(gid)
    if group["status"] == "closed":
        raise ValueError("讨论已结束，请先重新开启")
    unlimited = bool(group.get("unlimited"))
    members = await asyncio.to_thread(list_members, gid)
    if len(members) < 2:
        raise ValueError("群成员不足 2 人")

    round_ = int(group["current_round"]) + 1
    if not unlimited and round_ > int(group["max_rounds"]):
        # 达到轮次上限：补一次收口总结（final=True），未关联任务时自动建任务承接结论
        # replace=True：重开过的群（打回/细化后再收口）未完成子任务按新方案重拆
        summary_item, _, new_task = await _make_summary(
            gid, group, members, int(group["current_round"]), final=True, replace=True
        )
        await asyncio.to_thread(_close, gid)
        note = "已达轮次上限，讨论自动收口：主持人最终总结已生成"
        if new_task:
            note += f"，未关联任务已自动创建任务 #{new_task['id']}「{str(new_task['title'])[:40]}」承接结论"
        return {
            "round": round_, "status": "closed", "messages": [summary_item],
            "note": note,
        }

    await asyncio.to_thread(_set_round, gid, round_)

    seq0 = await asyncio.to_thread(_max_message_id, gid)
    produced: list[dict[str, Any]] = []
    closing = False
    mode = group["mode"]
    host = next((m for m in members if m["person_id"] == group["host_pid"]), members[0])
    pending_asks: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    asked_ids: set[str] = set()
    spoke_ids: set[str] = set()
    ask_hint = (
        "\n若对其他成员的观点有疑问，在末尾用 {{ask:姓名：具体问题}} 点名追问，"
        "系统会安排对方回应；没有疑问就不用写。"
    )
    # 点名圈人：发起人 @ 了谁，本轮就只让谁输出（直答模式，不再全员发言）
    pinned_ids: list[str] = list(group.get("pinned") or [])
    by_pid = {m["person_id"]: m for m in members}
    pinned_members = [by_pid[pid] for pid in pinned_ids if pid in by_pid]
    pinned_only = bool(pinned_members)
    focus_hint = f"\n\n本轮特别要求：{focus}" if focus else ""

    if pinned_only:
        # 圈谁谁输出：跳过主持人开场，只安排被 @ 的成员直接回应
        order = pinned_members
    elif mode == "host_picks":
        hint = (
            f"这是第 {round_} 轮群讨论，你是主持人。请先给出你的观点，"
            "然后在末尾用 {{next:姓名}} 点名下一位发言者。可选成员："
            + "、".join(m["name"] for m in members if m["person_id"] != host["person_id"])
            + "。\n\n本轮话题：" + group["topic"] + ask_hint + focus_hint
        )
        think = await asyncio.to_thread(append_thinking, gid, round_, host, hint)
        reply, result = await _speak(gid, host, round_, hint)
        if reply:
            picked = _resolve_next(reply, members, host)
            asks = _parse_asks(reply, members, host)
            pending_asks.extend(asks)
            asked_ids |= {t["person_id"] for t, _, _ in asks}
            spoke_ids.add(host["person_id"])
            produced.append(await asyncio.to_thread(
                complete_message, gid, think["id"], "host", _clean_markup(reply),
                host.get("model", "") or (result.get("model") or {}).get("model", ""),
                _trace_from(result, str(result.get("reply") or "")),
            ))
            order = (
                [m for m in members if m["person_id"] == picked]
                if picked and picked != host["person_id"]
                else [m for m in members if m["person_id"] != host["person_id"]]
            )
        else:
            await asyncio.to_thread(
                complete_message, gid, think["id"], "system",
                f"（{host['name']} 本轮未发言：{_fail_reason(result)}）",
                host.get("model", ""), _trace_from(result, str(result.get("reply") or "")),
            )
            order = [m for m in members if m["person_id"] != host["person_id"]]
    else:
        # 轮流 / 自由：主持人也参与，按 turn_order 全员发言
        order = list(members)

    for m in order:
        notes = await asyncio.to_thread(_user_notes_since, gid, seq0)
        if pinned_only:
            hint = (
                f"这是第 {round_} 轮群讨论，话题：{group['topic']}。\n"
                "发起人本轮只 @ 点名了你，请直接回应发起人的问题或要求，"
                "结合你的角色给出简短、有依据的回答（300 字以内），不要替其他成员作答。"
                "不要输出 {{next}} / {{ask}} / {{done}} 等标记。"
                + _interrupt_hint(notes) + focus_hint
            )
        else:
            hint = (
                f"这是第 {round_} 轮群讨论，话题：{group['topic']}。"
                "请从你的角色出发回应，给出简短、有依据的增量观点（300 字以内）。"
                + _interrupt_hint(notes) + ask_hint + focus_hint
            )
            if mode in ("free", "round_robin"):
                hint += "\n若本轮没有增量观点，末尾输出 {{pass}}，不要为发言而发言；"
            if mode == "free":
                hint += "若认为讨论可以结束，输出 {{done}}。"
        think = await asyncio.to_thread(append_thinking, gid, round_, m, hint)
        reply, result = await _speak(gid, m, round_, hint)
        model_used = (result.get("model") or {}).get("model", "") or m.get("model", "")
        if not reply:
            await asyncio.to_thread(
                complete_message, gid, think["id"], "system",
                f"（{m['name']} 本轮未发言：{_fail_reason(result)}）",
                model_used, _trace_from(result, str(result.get("reply") or "")),
            )
            continue
        if _PASS.search(reply):
            await asyncio.to_thread(
                complete_message, gid, think["id"], "pass", "（本轮选择不发言）",
                model_used, _trace_from(result, str(result.get("reply") or "")),
            )
            continue
        done = False
        if not pinned_only:
            done = bool(_DONE.search(reply))
            asks = _parse_asks(reply, members, m)
            pending_asks.extend(asks)
            asked_ids |= {t["person_id"] for t, _, _ in asks}
        spoke_ids.add(m["person_id"])
        produced.append(await asyncio.to_thread(
            complete_message, gid, think["id"], "speech", _clean_markup(reply),
            model_used, _trace_from(result, str(result.get("reply") or "")),
        ))
        if done and not unlimited:
            closing = True
            break

    # 主持人圈人续聊：看到全场发言后，主持人可点名任何人继续输出（可点同一人），直到不再点名。
    # 发起人插话会实时注入主持人的判断环节——插话后主持人可以立刻调整圈谁。
    # 点名直答轮不做主持人续聊/追问，避免其他人跟着输出。
    chain_budget = 0 if pinned_only else (
        min(4, max(1, len(members) - 1)) if mode == "host_picks"
        else min(1, max(1, len(members) - 1))
    )
    chain = 0
    while chain < chain_budget:
        notes = await asyncio.to_thread(_user_notes_since, gid, seq0)
        follow = (
            f"第 {round_} 轮群讨论发言已告一段落，话题：{group['topic']}。你是主持人：\n"
            "若需要某些成员继续输出（论证不足、缺关键依据、或需要回应发起人插话），"
            "先用一两句点评说明每人要补什么，然后在末尾用 {{next:姓名}} 点名——"
            "可一次点多位（写多个 {{next:姓名}}，如 {{next:张三}} {{next:李四}}），也可点同一个人；"
            "若本轮信息已足够，不要输出 {{next}}，只输出「本轮先到这里」"
            "并简述当前共识。可选成员："
            + "、".join(m["name"] for m in members if m["person_id"] != host["person_id"]) + "。"
            + _interrupt_hint(notes) + focus_hint
        )
        think = await asyncio.to_thread(append_thinking, gid, round_, host, follow)
        reply, result = await _speak(gid, host, round_, follow)
        model_used = (result.get("model") or {}).get("model", "") or host.get("model", "")
        picked_all: list[str] = []
        if reply:
            picked_all = _resolve_next_all(reply, members, host)
            asks = _parse_asks(reply, members, host)
            pending_asks.extend(asks)
            asked_ids |= {t["person_id"] for t, _, _ in asks}
            spoke_ids.add(host["person_id"])
            # 纯规则兜底：主持人给了圈人点评但没输出 {{next}} 标记时，点第一个还没发言的成员
            if not picked_all and focus_hint and "{{next" not in reply:
                first = next((m for m in members if m["person_id"] != host["person_id"]
                              and m["person_id"] not in spoke_ids), None)
                if first is not None:
                    picked_all = [first["person_id"]]
            clean_host = _clean_markup(reply)
            if picked_all:
                names = "、".join(m["name"] for m in members if m["person_id"] in picked_all)
                clean_host = f"〔圈人：{names}〕\n" + clean_host
            produced.append(await asyncio.to_thread(
                complete_message, gid, think["id"], "host", clean_host,
                model_used, _trace_from(result, str(result.get("reply") or "")),
            ))
        else:
            await asyncio.to_thread(
                complete_message, gid, think["id"], "system",
                f"（主持人圈人判断未输出：{_fail_reason(result)}）",
                model_used, _trace_from(result, str(result.get("reply") or "")),
            )
            break
        if not picked_all:
            break
        targets = [m for m in members if m["person_id"] in picked_all]
        if not targets:
            break
        # 一次可点多人：逐个让被点名的人继续输出
        chain += len(targets)
        for target in targets:
            mhint = (
                f"第 {round_} 轮群讨论，主持人点名你继续输出：\n「{_clean_markup(reply)[:300]}」\n"
                "请针对点名理由继续深化：补新增依据、补齐缺口或回应主持人与发起人的要求（300 字以内）。"
                "确实没有增量就在末尾输出 {{pass}}。" + ask_hint + focus_hint
            )
            think = await asyncio.to_thread(append_thinking, gid, round_, target, mhint)
            reply, result = await _speak(gid, target, round_, mhint)
            model_used = (result.get("model") or {}).get("model", "") or target.get("model", "")
            if not reply:
                await asyncio.to_thread(
                    complete_message, gid, think["id"], "system",
                    f"（{target['name']} 被点名后未输出：{_fail_reason(result)}）",
                    model_used, _trace_from(result, str(result.get("reply") or "")),
                )
                continue
            if _PASS.search(reply):
                await asyncio.to_thread(
                    complete_message, gid, think["id"], "pass", "（被点名后表示没有增量）",
                    model_used, _trace_from(result, str(result.get("reply") or "")),
                )
                continue
            asks = _parse_asks(reply, members, target)
            pending_asks.extend(asks)
            asked_ids |= {t["person_id"] for t, _, _ in asks}
            spoke_ids.add(target["person_id"])
            produced.append(await asyncio.to_thread(
                complete_message, gid, think["id"], "speech", _clean_markup(reply),
                model_used, _trace_from(result, str(result.get("reply") or "")),
            ))
            if _DONE.search(reply) and not unlimited:
                closing = True
                break
        if closing:
            break

    # 组内对话：被点名的人回应，回应里还能继续追问，直到疑问清零或到达上限
    dialogue_count = 0
    max_dialogue = min(6, len(members) * 3)
    while pending_asks and dialogue_count < max_dialogue:
        target, question, asker = pending_asks.pop(0)
        hint = (
            f"第 {round_} 轮组内追问：{asker['name']} 对你说：「{question}」。\n"
            "请直接回应这个疑问，说清你的依据和职责边界（200 字以内）。"
            "若还需要别人补充，末尾用 {{ask:姓名：具体问题}}；"
            "若疑问已澄清，末尾输出 {{done}}。" + focus_hint
        )
        think = await asyncio.to_thread(append_thinking, gid, round_, target, hint)
        reply, result = await _speak(gid, target, round_, hint)
        model_used = (result.get("model") or {}).get("model", "") or target.get("model", "")
        if not reply:
            await asyncio.to_thread(
                complete_message, gid, think["id"], "system",
                f"（{target['name']} 未回应追问：{_fail_reason(result)}）",
                model_used, _trace_from(result, str(result.get("reply") or "")),
            )
        else:
            if _DONE.search(reply):
                pending_asks.clear()
            pending_asks.extend(_parse_asks(reply, members, target))
            produced.append(await asyncio.to_thread(
                complete_message, gid, think["id"], "reply", _clean_markup(reply),
                model_used, _trace_from(result, str(result.get("reply") or "")),
            ))
        dialogue_count += 1

    # 还有没澄清的疑问：主持人给临时边界，保证一轮能收口，不把人卡死
    if pending_asks:
        questions = "；".join(
            f"{asker['name']}→{target['name']}：{q}" for target, q, asker in pending_asks
        )
        hint = (
            f"第 {round_} 轮还有未澄清的疑问：{questions}。\n"
            "请主持人给出临时边界裁定：谁负责什么、谁不负责什么、还缺谁的输入。"
            "只输出裁定正文，200 字以内。"
        )
        think = await asyncio.to_thread(append_thinking, gid, round_, host, hint)
        reply, result = await _speak(gid, host, round_, hint)
        model_used = (result.get("model") or {}).get("model", "") or host.get("model", "")
        if reply:
            produced.append(await asyncio.to_thread(
                complete_message, gid, think["id"], "host", _clean_markup(reply),
                model_used, _trace_from(result, str(result.get("reply") or "")),
            ))
        else:
            await asyncio.to_thread(
                complete_message, gid, think["id"], "system",
                f"（主持人未裁定剩余疑问：{_fail_reason(result)}）",
                model_used, _trace_from(result, str(result.get("reply") or "")),
            )
        pending_asks.clear()

    # 每轮收尾：本轮有实际输出（或被追问过）的成员形成边界总结，主持人才做全局收口；
    # 没发言的成员不强制重复输出——目标是方案全面，不是人人表态
    # 点名直答轮不生成个人总结/主持人总结，只保留被 @ 成员的回复本身
    personal: list[dict[str, Any]] = []
    for m in ([] if pinned_only else members):
        if m["person_id"] not in spoke_ids and m["person_id"] not in asked_ids:
            continue
        hint = (
            f"第 {round_} 轮收尾，请作为{m['name']}（{m.get('role_name') or '成员'}）给出个人总结。\n"
            "必须包含三点：1）我确认的结论；2）我的职责边界——我负责什么、不负责什么、依赖谁；"
            "3）是否还有未解决疑问（没有就写「无」）。200 字以内，"
            "不要输出 {{next}}/{{done}}/{{ask}}。"
        )
        think = await asyncio.to_thread(append_thinking, gid, round_, m, hint)
        reply, result = await _speak(gid, m, round_, hint)
        model_used = (result.get("model") or {}).get("model", "") or m.get("model", "")
        trace = _trace_from(result, str(result.get("reply") or ""))
        if _is_bad_summary(reply, result):
            clean = await asyncio.to_thread(_rule_personal_summary, gid, round_, m)
            payload = {
                "status": "done", "mode": "rules-fallback", "final": False,
                "fallback": True, "needs_attention": bool(trace.get("needs_attention")),
                "reason": trace.get("reason") or "模型未返回可用总结，已用本人发言生成边界总结",
                "tools": trace.get("tools") or [],
                "tool_count": int(trace.get("tool_count") or 0),
            }
        else:
            clean = _clean_markup(reply)
            payload = dict(trace)
            payload["final"] = False
        item = await asyncio.to_thread(
            complete_message, gid, think["id"], "personal", clean, model_used, payload
        )
        produced.append(item)
        personal.append(item)

    summary_item: dict[str, Any] | None = None
    if not pinned_only:
        summary_item, _, _ = await _make_summary(
            gid, group, members, round_, final=closing, focus=focus, replace=True
        )
        produced.append(summary_item)
    # 点名已消费：本轮之后清空，避免下轮重复圈同一批人；若期间发起了新的点名则保留新的
    if pinned_ids:
        current = await asyncio.to_thread(get_group, gid)
        if list((current or {}).get("pinned") or []) == pinned_ids:
            await asyncio.to_thread(set_pinned, gid, [])
    # 成员拍板（closing）或主持人总结带收敛标记（payload.final 升级）都要关群
    if closing or bool((summary_item or {}).get("payload", {}).get("final")):
        await asyncio.to_thread(_close, gid)

    final = await asyncio.to_thread(get_group, gid)
    try:
        from workbench import dispatch

        await asyncio.to_thread(
            dispatch.discussion, gid, final, summary_item, produced,
            len(members),
        )
    except Exception as exc:
        print(f"[workbench] IM 讨论分发跳过：{exc}", flush=True)
    if pinned_only:
        answered = [m["name"] for m in pinned_members if m["person_id"] in spoke_ids]
        missed = [m["name"] for m in pinned_members if m["person_id"] not in spoke_ids]
        note = "点名直答：仅 " + ("、".join(answered) if answered else "（无人输出）") + " 发言"
        if missed:
            note += "；" + "、".join(missed) + " 未输出"
        note += "，可继续发话题"
    else:
        tail = (
            f"组内追问 {dialogue_count} 次；"
            f"{len(personal)}/{len(members)} 人已形成个人边界总结；主持人已收口"
        )
        did_close = closing or bool((summary_item or {}).get("payload", {}).get("final"))
        note = tail + ("，讨论结束" if did_close else "，可继续发话题")
    return {
        "round": round_, "status": final["status"], "messages": produced,
        "note": note,
    }


def _summary_hint(
    topic: str, round_: int, *, task_id: int = 0, final: bool = False, focus: str = "",
    unlimited: bool = False, last_signature: str = "",
) -> str:
    """主持人总结提示。非收口：整合成统一方案并推动收敛；收口：产出可开工的实施方案。"""
    if not final:
        hint = (
            f"这是第 {round_} 轮群讨论的主持人收尾总结，话题：{topic}。\n"
            "你不是在罗列各人观点，而是在整合方案：把成员发言收敛成一份统一的推进方案。\n"
            "只输出总结正文，按以下结构（400 字以内），不要逐字复述发言，"
            "不要输出 {{next}}，不要杜撰记录里没有的事实：\n"
            "1）当前统一方案：已达成一致的做法与关键取舍理由；\n"
            "2）本轮确定的设计决策：谁负责什么、改动落在哪些模块/接口；\n"
            "3）剩余分歧与待定项：还差谁的输入、需要什么事实依据。\n"
        )
        if unlimited:
            # 无限聊：不关群，主持人每轮自主判断「有没有值得立刻落地的事」
            hint += (
                "\n这是无限聊群，讨论不会自动结束，不要输出 {{done}}。"
                "\n本轮结束后由你自主判断：如果已经出现了明确、可开工、值得记下来的行动项，"
                "就在总结正文之后单独输出一行任务标记；如果只是继续讨论、没有需要马上落地的具体工作，"
                "就什么都不要输出，不要为了凑数硬建任务。\n"
                '任务标记格式：{{tasks:{"reason":"为什么现在要落这批任务（100 字内）",'
                '"tasks":[{"title":"动词开头并指明落点","note":"改哪里/怎么改/怎么验证",'
                '"priority":"low/medium/high/urgent","assignee":"群里确认的负责人或留空"}]}}}\n'
                "要求：只覆盖本轮讨论里确认过的内容，title 必须是具体动作而不是「继续讨论」；"
                "没有新增行动项时绝对不要输出 {{tasks}}。"
            )
            if task_id:
                hint += (
                    f"\n本群已关联任务 #{task_id}：新落的任务会作为子任务挂到这条任务下，"
                    "不要重复输出已经建过的任务。"
                )
            if last_signature:
                hint += (
                    "\n注意：同一批任务刚刚已经落过，除非本轮有实质新增或变更，"
                    "否则不要重复输出 {{tasks}}。"
                )
        else:
            hint += (
                "\n若这份统一方案已完整、可直接开工实施，在总结最末尾单独输出一行 {{done}}，"
                "系统会自动结束讨论并生成最终实施方案、拆出任务；"
                "方案还不完整就绝对不要输出 {{done}}，继续把分歧和待定项写清楚。"
            )
        if focus:
            hint += f"\n\n本轮特别要求：{focus}"
        return hint
    hint = (
        f"这是群讨论「{topic}」的收口。请把全部讨论收敛成一份可直接开工的实施方案，"
        "依据只能来自讨论中确认过的内容，不要编造，不要输出 {{next}}/{{done}}。\n"
        "按以下结构输出（800 字以内）：\n"
        "1）目标与验收口径：改什么、改到什么程度算完成；\n"
        "2）方案设计：核心思路、关键决策与取舍理由、涉及模块/文件/接口落点；\n"
        "3）实施步骤：按依赖顺序排列，每步有明确产出；\n"
        "4）风险与回滚点（没有就写「无」）。"
    )
    if focus:
        hint += f"\n\n本次收口特别要求：{focus}"
    if task_id:
        hint += (
            "\n\n本群关联了细化任务，请在实施方案之后附一个结构化子任务清单，"
            "用 {{subtasks:[...]}} 包裹，每项含 title（必填）、note、"
            "priority（low/medium/high/urgent）、assignee（可留空）。"
            "子任务是实施步骤的逐条落地：title 动词开头并指明落点，"
            "note 写清改哪里、怎么改、怎么验证；只覆盖讨论里确认过的内容。"
        )
    else:
        hint += (
            "\n\n本群未关联任务，收口后会自动以本讨论新建一条任务承接整份方案。"
            "请在实施方案之后附一个结构化子任务清单，用 {{subtasks:[...]}} 包裹，"
            "每项含 title（必填）、note、priority（low/medium/high/urgent）、"
            "assignee（可留空）。子任务是实施步骤的逐条落地：title 动词开头并指明落点，"
            "note 写清改哪里、怎么改、怎么验证；只覆盖讨论里确认过的内容。"
        )
    return hint


def _create_task_from_summary(group: dict[str, Any], summary_text: str) -> dict[str, Any]:
    """收口时群未关联任务：用讨论话题建一条新任务，结论写进描述，子任务落它下面。"""
    topic = str(group.get("topic") or "").strip()
    first_line = topic.splitlines()[0].strip() if topic else ""
    title = re.sub(r"\s+", " ", first_line)[:80] or f"群讨论 #{int(group['id'])} 结论"
    desc = (
        f"来自群讨论 #{int(group['id'])}（{group.get('mode_label') or ''} · "
        f"第 {int(group.get('current_round') or 0)} 轮收口）的结论：\n\n{str(summary_text).strip()[:6000]}"
    )
    task = repo.create_task(title, description=desc, source="discussion")
    # 回写关联：群挂到新任务上，重复收口不会再建第二条任务，子任务也落到同一条下
    with transaction() as conn:
        conn.execute(
            "UPDATE discussions SET task_id=?, updated_at=? WHERE id=?",
            (int(task["id"]), _now(), int(group["id"])),
        )
    group["task_id"] = int(task["id"])
    return task


# 模型网关/代理可能把错误文本当回复正文返回（HTTP 200）：必须识别为失败，
# 否则错误串会落进发言和总结，甚至被写进自动创建的任务描述
_MODEL_ERROR_RE = re.compile(
    r"\[本地模型错误\]|代理转发中断|ConnectError|All connection attempts failed|"
    r"\[运行提示\]|模型调用失败",
)


def _looks_like_model_error(text: str) -> bool:
    """区分「代理把错误串当回复」与「正文引用了历史里的错误串」。

    代理故障的回复就是错误串本身（很短或以其开头）；总结里引用历史故障发言
    属正常内容，不应把整条总结判成失败。
    """
    t = str(text or "").strip()
    if not t:
        return False
    if not _MODEL_ERROR_RE.search(t):
        return False
    return (
        t.startswith("[本地模型错误]")
        or t.startswith("代理转发中断")
        or len(t) < 160
    )


def _is_bad_summary(reply: str, result: dict[str, Any]) -> bool:
    """主持人没给出可用总结：空回复、运行提示、显式错误或离线规则路径。"""
    text = str(reply or "")
    if not text.strip():
        return True
    if _looks_like_model_error(text):
        return True
    if any(k in text for k in ("Network error", "Connection error")):
        return True
    if result.get("error"):
        return True
    if str(result.get("mode") or "") == "rules-fallback":
        return True
    return False


def _rule_summary(gid: int, round_: int, *, final: bool = False) -> str:
    """主持人模型不可用时，按真实发言拼一份可交付的离线总结。"""
    if final:
        rows = connection().execute(
            "SELECT speaker,role_name,content FROM discussion_messages "
            "WHERE discussion_id=? AND kind IN ('speech','host') ORDER BY id DESC LIMIT 16",
            (gid,),
        ).fetchall()
    else:
        rows = connection().execute(
            "SELECT speaker,role_name,content FROM discussion_messages "
            "WHERE discussion_id=? AND round=? AND kind IN ('speech','host') ORDER BY id",
            (gid, int(round_)),
        ).fetchall()
    if final:
        rows = list(reversed(rows))
    lines = []
    for row in rows:
        text = str(row["content"] or "").strip().replace("\n", " ")
        if text:
            who = row["speaker"] or "成员"
            role = row["role_name"] or ""
            lines.append(f"- {who}（{role}）：{text[:180]}")
    if not lines:
        return (
            f"主持人总结（第 {round_} 轮）：本轮没有收到有效发言，暂未形成结论。"
            "请补充话题或检查成员模型配置后再推进一轮。"
        )
    return (
        f"主持人总结（第 {round_} 轮，离线兜底）：\n"
        f"结论：本轮收到 {len(lines)} 条有效发言，关键点如下，最终取舍仍需人工确认。\n"
        "要点：\n" + "\n".join(lines[:8]) + "\n"
        "待办：请确认负责人和下一步时间，再把结论落到任务里。"
    )


def _rule_personal_summary(
    gid: int, round_: int, member: dict[str, Any], pending_questions: list[str] | None = None,
) -> str:
    """成员模型不可用时，用本人本轮发言拼一份明确的边界总结。"""
    rows = connection().execute(
        "SELECT content FROM discussion_messages "
        "WHERE discussion_id=? AND round=? AND person_id=? "
        "AND kind IN ('speech','host','reply','pass') ORDER BY id",
        (gid, int(round_), member["person_id"]),
    ).fetchall()
    lines = [str(r["content"] or "").strip().replace("\n", " ") for r in rows]
    lines = [x for x in lines if x]
    own = lines[-1][:180] if lines else "本轮没有可用发言，需人工补充"
    role = member.get("role_name") or "成员"
    qs = "；".join(str(q)[:80] for q in (pending_questions or [])[:3])
    return (
        f"{member['name']}的个人边界总结（离线兜底）：\n"
        f"我的结论：{own}\n"
        f"我的边界：负责{role}范围内的判断与交付；不替其他角色拍板；依赖群里确认的输入再推进。\n"
        f"未解决疑问：{qs or '无（如仍有疑问，请点名追问）'}"
    )


async def _apply_task_intent(
    gid: int, group: dict[str, Any], members: list[dict[str, Any]], round_: int,
    reply: str, summary_item: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """无限聊每轮：主持人自主判断出的行动项 → 建任务/子任务 + 群里贴任务卡。

    同一批任务重复出现时按签名跳过，避免每轮刷屏；未关联任务时自动建一条
    承接讨论结论，后续再落的任务都作为子任务挂到这条上。
    """
    intent = await asyncio.to_thread(_parse_task_intent, reply)
    if not intent or not intent.get("tasks"):
        return None
    plan = intent["tasks"]
    sig = _task_signature(plan)
    last = await asyncio.to_thread(_last_task_payload, gid)
    if last and str(last.get("signature") or "") == sig:
        return None
    task_id = int(group.get("task_id") or 0)
    new_task: dict[str, Any] | None = None
    if not task_id:
        text = str((summary_item or {}).get("content") or "").strip()
        new_task = await asyncio.to_thread(_create_task_from_summary, group, text)
        task_id = int(new_task["id"])
    created: list[dict[str, Any]] = []
    try:
        created = await asyncio.to_thread(subtasks.refresh_from_plan, task_id, plan, gid)
    except (KeyError, ValueError):
        created = []
    host = next((m for m in members if m["person_id"] == group["host_pid"]), members[0] if members else None)
    reason = str(intent.get("reason") or "").strip()
    content = (
        (reason + "\n\n" if reason else "")
        + f"主持人判断本轮有 {len(plan)} 项可落地工作，已写入任务 #{task_id}"
        + ("（本群原未关联任务，已自动新建任务承接结论）" if new_task else "（挂到本群已关联的任务下）")
        + f"：新增/重拆子任务 {len(created)} 条，可在群里直接发起执行。"
    )
    payload = {
        "status": "done",
        "task_id": int(task_id),
        "signature": sig,
        "reason": reason,
        "plan": plan,
        "subtask_ids": [s["id"] for s in created],
        "new_task": bool(new_task),
    }
    return await asyncio.to_thread(
        append, gid, int(round_), (host or {}).get("person_id", ""), "task", content,
        (host or {}).get("name", "主持人"), (host or {}).get("role_name", ""),
        (host or {}).get("model", ""), payload,
    )


async def _make_summary(
    gid: int, group: dict[str, Any], members: list[dict[str, Any]], round_: int,
    *, final: bool = False, replace: bool = False, focus: str = "",
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    """生成一条主持人总结消息（thinking 原位更新为 summary），不负责关群。

    final=True 时才解析 subtasks 拆子任务：每轮自动总结不应该重复拆任务。
    收口时群未关联任务则自动以本讨论新建一条任务承接结论，子任务落到新任务下。
    replace=True 表示重审替换：未完成子任务按新方案重拆，已完成项保留。
    """
    host = next((m for m in members if m["person_id"] == group["host_pid"]), members[0] if members else None)
    if host is None:
        item = await asyncio.to_thread(
            append, gid, int(round_), "", "summary", "主持人缺失，未能生成总结。",
            "系统", "", "", {"status": "done", "fallback": True, "needs_attention": True},
        )
        return item, [], None

    # 无限聊：每轮总结都可能是「落任务」的判断点；关群只能由人工显式操作
    unlimited = bool(group.get("unlimited")) and not final
    last_sig = ""
    if unlimited:
        last = await asyncio.to_thread(_last_task_payload, gid)
        last_sig = str((last or {}).get("signature") or "")
    task_id = int(group.get("task_id") or 0)
    hint = _summary_hint(
        str(group.get("topic") or ""), int(round_), task_id=task_id, final=final, focus=focus,
        unlimited=unlimited, last_signature=last_sig,
    )
    think = await asyncio.to_thread(append_thinking, gid, int(round_), host, hint)
    reply, result = await _speak(gid, host, int(round_), hint)
    if not final and not unlimited and "{{done}}" in reply:
        # 主持人判断方案已完整可开工：升级为收口，按实施方案口径重新生成（带子任务清单）
        final = True
        await asyncio.to_thread(
            complete_message, gid, think["id"], "system",
            "（主持人判断统一方案已完整可开工，自动转入收口：生成最终实施方案并拆任务）",
            "", {"status": "done", "auto_closed": True},
        )
        task_id = int(group.get("task_id") or 0)
        hint = _summary_hint(
            str(group.get("topic") or ""), int(round_), task_id=task_id, final=True, focus=focus
        )
        think = await asyncio.to_thread(append_thinking, gid, int(round_), host, hint)
        reply, result = await _speak(gid, host, int(round_), hint)
    trace = _trace_from(result, str(result.get("reply") or ""))
    created: list[dict[str, Any]] = []
    new_task: dict[str, Any] | None = None

    if _is_bad_summary(reply, result):
        clean = await asyncio.to_thread(_rule_summary, gid, int(round_), final=final)
        if final and not task_id:
            new_task = await asyncio.to_thread(_create_task_from_summary, group, clean)
        payload = {
            "status": "done",
            "mode": "rules-fallback",
            "reason": trace.get("reason") or "主持人未返回可用总结，已用本轮发言生成离线总结",
            "needs_attention": bool(trace.get("needs_attention")),
            "tools": trace.get("tools") or [],
            "tool_count": int(trace.get("tool_count") or 0),
            "final": final,
            "fallback": True,
        }
        if new_task:
            payload["task_id"] = int(new_task["id"])
        model = host.get("model", "")
    else:
        plan = _parse_subtasks(reply) if final else []
        if final and not task_id:
            new_task = await asyncio.to_thread(
                _create_task_from_summary, group, _clean_subtasks(reply)
            )
            clean = _clean_subtasks(reply)
            target = int(new_task["id"])
        else:
            clean = _clean_subtasks(reply) if (task_id or unlimited) else _clean_markup(reply)
            target = task_id
        if plan and target:
            try:
                if replace:
                    created = await asyncio.to_thread(subtasks.refresh_from_plan, target, plan, gid)
                else:
                    created = await asyncio.to_thread(subtasks.create_from_plan, target, plan, gid)
            except (KeyError, ValueError):
                created = []
        if final and target:
            await asyncio.to_thread(_refresh_task_plan, target, clean)
        payload = dict(trace)
        payload["final"] = final
        if final and target:
            payload["task_id"] = int(target)
        if new_task:
            payload["task_id"] = int(new_task["id"])
        if created:
            payload["subtask_ids"] = [s["id"] for s in created]
        model = host.get("model", "") or (result.get("model") or {}).get("model", "")

    item = await asyncio.to_thread(
        complete_message, gid, think["id"], "summary", clean, model, payload
    )
    if unlimited and not _is_bad_summary(reply, result):
        await _apply_task_intent(gid, group, members, round_, reply, item)
    return item, created, new_task


def _refresh_task_plan(task_id: int, plan_text: str) -> None:
    """讨论来源的任务，收口方案更新时同步刷新描述，任务块始终呈现最新方案。"""
    try:
        task = repo.get_task(int(task_id))
    except KeyError:
        return
    if task.get("source") != "discussion":
        return
    desc = f"来自群讨论的实施方案（自动同步）：\n\n{str(plan_text).strip()[:6000]}"
    repo.update_task(int(task_id), description=desc)


def _find_final_summary_row(gid: int) -> Any:
    """最近一条仍有效的收口总结（final=True 且未被作废）。"""
    rows = connection().execute(
        "SELECT id,payload FROM discussion_messages WHERE discussion_id=? AND kind='summary' "
        "ORDER BY id DESC LIMIT 8",
        (int(gid),),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except (ValueError, TypeError):
            payload = {}
        if isinstance(payload, dict) and payload.get("final") and not payload.get("superseded"):
            return row
    return None


def _supersede_summary(gid: int, message_id: int) -> None:
    """把旧收口总结标记作废：不删数据，前端不再展示。"""
    row = connection().execute(
        "SELECT payload FROM discussion_messages WHERE id=? AND discussion_id=?",
        (int(message_id), int(gid)),
    ).fetchone()
    if row is None:
        return
    try:
        payload = json.loads(row["payload"]) if row["payload"] else {}
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload["superseded"] = True
    with transaction() as conn:
        conn.execute(
            "UPDATE discussion_messages SET payload=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False), int(message_id)),
        )


def _set_message_content(gid: int, message_id: int, content: str) -> dict[str, Any]:
    with transaction() as conn:
        conn.execute(
            "UPDATE discussion_messages SET content=? WHERE id=? AND discussion_id=?",
            (str(content), int(message_id), int(gid)),
        )
    row = connection().execute(
        "SELECT * FROM discussion_messages WHERE id=?", (int(message_id),)
    ).fetchone()
    return _message(row)


async def summarize(gid: int) -> dict[str, Any]:
    """主持人收尾总结：落一条 kind=summary，并把群状态置为 closed。

    手动总结按 final=True 处理：解析 ``{{subtasks:[...]}}`` 拆子任务；
    群未关联任务时自动建任务承接。已有收口总结时重审替换：旧总结自动作废、
    未完成子任务按新版重拆（已完成项保留）。
    """
    ensure_tables()
    async with _lock_for(gid):
        group = await asyncio.to_thread(get_group, gid)
        if group is None:
            raise KeyError(gid)
        members = await asyncio.to_thread(list_members, gid)
        if not members:
            raise ValueError("群成员不足")
        old_summary = await asyncio.to_thread(_find_final_summary_row, gid)
        if old_summary is not None:
            await asyncio.to_thread(_supersede_summary, gid, int(old_summary["id"]))
        item, created, new_task = await _make_summary(
            gid, group, members, int(group["current_round"]), final=True,
            replace=old_summary is not None,
        )
        await asyncio.to_thread(_close, gid)
        return {
            "message": item,
            "status": "closed",
            "subtasks": created,
            "task": new_task,
            "replaced": old_summary is not None,
        }


async def correct_summary(gid: int, content: str) -> dict[str, Any]:
    """人工修正收口总结：更新文本；文本带 ``{{subtasks:...}}`` 时按修正版重拆子任务。"""
    ensure_tables()
    async with _lock_for(gid):
        group = await asyncio.to_thread(get_group, gid)
        if group is None:
            raise KeyError(gid)
        row = await asyncio.to_thread(_find_final_summary_row, gid)
        if row is None:
            raise ValueError("该群还没有收口总结，请先「重新总结」收口")
        text = str(content or "").strip()
        if not text:
            raise ValueError("总结内容不能为空")
        plan = _parse_subtasks(text)
        clean = _clean_subtasks(text) if plan else _clean_markup(text)
        created: list[dict[str, Any]] = []
        task_id = int(group.get("task_id") or 0)
        if plan and not task_id:
            new_task = await asyncio.to_thread(_create_task_from_summary, group, clean)
            task_id = int(new_task["id"])
        if plan and task_id:
            try:
                created = await asyncio.to_thread(subtasks.refresh_from_plan, task_id, plan, gid)
            except (KeyError, ValueError):
                created = []
        item = await asyncio.to_thread(_set_message_content, gid, int(row["id"]), clean)
        return {"message": item, "subtasks": created, "task_id": task_id}


# ---------------------------------------------------------------------------
# 方案细化 / 人工打回重对齐：让讨论出的方案真落到可执行的任务上
# ---------------------------------------------------------------------------

_REFINE_FOCUS = (
    "细化模式：把已确定的实施方案细化到可直接开工的粒度——每步改哪个文件/接口、"
    "参数与返回怎么定、边界与异常怎么处理、怎么验证；发现方案缺口直接给出补齐方案，"
    "不要发散新方向。"
)


async def refine(gid: int, rounds: int = 2) -> dict[str, Any]:
    """方案细化：重开群再推 N 轮细化讨论，最后重审替换收口总结并按新方案重拆子任务。

    期间轮次上限不够就自动抬高，避免细化轮触发「达上限自动收口」抢跑。
    """
    ensure_tables()
    rounds = max(1, min(int(rounds or 2), 4))
    async with _lock_for(gid):
        group = await asyncio.to_thread(get_group, gid)
        if group is None:
            raise KeyError(gid)
        members = await asyncio.to_thread(list_members, gid)
        if len(members) < 2:
            raise ValueError("群成员不足 2 人")
        if group["status"] == "closed":
            await asyncio.to_thread(update_group, gid, {"status": "open"})
        needed = int(group["current_round"]) + rounds + 1
        if int(group["max_rounds"]) < needed:
            await asyncio.to_thread(update_group, gid, {"max_rounds": needed})
        for i in range(rounds):
            await asyncio.to_thread(
                append, gid, int(group["current_round"]), "", "system",
                f"（进入方案细化：第 {i + 1}/{rounds} 轮细化讨论，"
                "结束后重出实施方案并按新方案重拆子任务）",
                "系统", "", "", {"status": "done", "refine": True, "refine_round": i + 1},
            )
            await _run_round_locked(gid, focus=_REFINE_FOCUS)
        group = await asyncio.to_thread(get_group, gid)
        members = await asyncio.to_thread(list_members, gid)
        old = await asyncio.to_thread(_find_final_summary_row, gid)
        if old is not None:
            await asyncio.to_thread(_supersede_summary, gid, int(old["id"]))
        item, created, new_task = await _make_summary(
            gid, group, members, int(group["current_round"]), final=True,
            replace=old is not None, focus=_REFINE_FOCUS,
        )
        await asyncio.to_thread(_close, gid)
        note = f"方案细化完成（{rounds} 轮）：收口总结已重审替换"
        if created:
            note += f"，按新方案重拆 {len(created)} 条子任务（已完成项保留）"
        return {
            "message": item, "status": "closed", "subtasks": created,
            "task": new_task, "replaced": old is not None, "rounds": rounds,
            "note": note,
        }


async def realign(gid: int, note: str = "") -> dict[str, Any]:
    """人工打回：落一条带审核意见的消息，重开群让成员重新对齐，下次收口重拆任务。"""
    ensure_tables()
    async with _lock_for(gid):
        group = await asyncio.to_thread(get_group, gid)
        if group is None:
            raise KeyError(gid)
        note = str(note or "").strip()[:1000]
        item = await asyncio.to_thread(
            append, gid, int(group["current_round"]), "", "system",
            f"（人工打回，方案需要重新对齐。审核意见：{note or '未填写，请按群内结论自查方案缺口'}）"
            "请成员针对审核意见逐条回应并修正方案，收口后会重出实施方案并重拆子任务。",
            "审核人", "", "", {"status": "done", "realign": True, "note": note},
        )
        if group["status"] == "closed":
            await asyncio.to_thread(update_group, gid, {"status": "open"})
        return {"message": item, "status": "open", "note": note}


async def make_task_from_message(gid: int, message_id: int) -> dict[str, Any]:
    """把一条收口总结落成任务块：解析 {{subtasks}} 建任务拆子任务，回写 payload.task_id。

    群已关联任务就直接挂到那条任务下（有 subtasks 标记则拆子任务）；没有就新建任务承接。
    """
    ensure_tables()
    async with _lock_for(gid):
        group = await asyncio.to_thread(get_group, gid)
        if group is None:
            raise KeyError(gid)
        row = connection().execute(
            "SELECT * FROM discussion_messages WHERE id=? AND discussion_id=?",
            (int(message_id), int(gid)),
        ).fetchone()
        if row is None:
            raise KeyError(f"消息 {message_id} 不存在")
        msg = _message(row)
        payload = msg.get("payload") or {}
        if payload.get("task_id"):
            raise ValueError("这条总结已有任务块，无需重复生成")
        text = str(msg.get("content") or "")
        plan = _parse_subtasks(text)
        task_id = int(group.get("task_id") or 0)
        created: list[dict[str, Any]] = []
        new_task: dict[str, Any] | None = None
        if plan and task_id:
            created = await asyncio.to_thread(subtasks.create_from_plan, task_id, plan, gid)
        elif not task_id:
            clean = _clean_subtasks(text) if plan else text
            new_task = await asyncio.to_thread(_create_task_from_summary, group, clean)
            task_id = int(new_task["id"])
            if plan:
                created = await asyncio.to_thread(subtasks.create_from_plan, task_id, plan, gid)
        payload["task_id"] = int(task_id)
        with transaction() as conn:
            conn.execute(
                "UPDATE discussion_messages SET payload=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), int(message_id)),
            )
        clean_msg = _clean_subtasks(text) if plan else None
        if clean_msg is not None:
            await asyncio.to_thread(_set_message_content, gid, int(message_id), clean_msg)
        task = await asyncio.to_thread(repo.get_task, int(task_id))
        return {"message_id": int(message_id), "task": task, "subtasks": created}


def task_blocks(gid: int) -> list[dict[str, Any]]:
    """群内全部任务块（任务 + 子任务），供前端在收口总结里直接渲染与执行。"""
    ensure_tables()
    ids: list[int] = []
    group = get_group(gid)
    if group and group.get("task_id"):
        ids.append(int(group["task_id"]))
    rows = connection().execute(
        "SELECT payload FROM discussion_messages WHERE discussion_id=?", (int(gid),)
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except (ValueError, TypeError):
            payload = {}
        tid = int(payload.get("task_id") or 0) if isinstance(payload, dict) else 0
        if tid and tid not in ids:
            ids.append(tid)
    blocks: list[dict[str, Any]] = []
    for tid in ids:
        try:
            task = repo.get_task(tid)
        except KeyError:
            continue
        blocks.append({"task": task, "subtasks": subtasks.list_subtasks(tid)})
    return blocks


# ---------------------------------------------------------------------------
# 群里直接执行任务：发起运行 → 进度回帖 → 完成后把过程压缩成一条总结
# ---------------------------------------------------------------------------


def _patch_message_payload(gid: int, message_id: int, patch: dict[str, Any]) -> None:
    """局部更新消息 payload（执行进度刷新用，不动正文与消息类型）。"""
    row = connection().execute(
        "SELECT payload FROM discussion_messages WHERE id=? AND discussion_id=?",
        (int(message_id), int(gid)),
    ).fetchone()
    if row is None:
        return
    try:
        data = json.loads(row["payload"]) if row["payload"] else {}
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.update(patch)
    with transaction() as conn:
        conn.execute(
            "UPDATE discussion_messages SET payload=? WHERE id=?",
            (json.dumps(data, ensure_ascii=False), int(message_id)),
        )


def _execution_summary(run: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """把一次运行的「简要过程 + 交付摘要 + 关键节点」压成群里一条总结。"""
    status = str(run.get("status") or "")
    label = str(run.get("status_label") or status)
    brief = str(run.get("brief") or "").strip()
    summary = str(run.get("summary") or "").strip()
    error = str(run.get("error") or "").strip()
    key_steps: list[dict[str, Any]] = []
    for st in (run.get("steps") or [])[:400]:
        if not isinstance(st, dict):
            continue
        kind = str(st.get("kind") or "")
        if kind in ("err", "warn", "done", "phase") or (
            kind in ("item", "tool") and int(st.get("ok") or 0)
        ):
            key_steps.append({
                "kind": kind,
                "title": str(st.get("title") or "")[:200],
                "detail": str(st.get("detail") or "")[:400],
            })
        if len(key_steps) >= 8:
            break
    done_items = [
        str(it.get("text") or it.get("title") or "")[:200]
        for it in (run.get("checklist") or [])
        if isinstance(it, dict) and it.get("status") == "done"
    ][:8]
    lines = [
        f"任务 #{int(run.get('task_id') or 0)}「{str(run.get('title') or '')[:80]}」执行{label}",
        f"运行 #{int(run.get('id') or 0)} · {run.get('mode_label') or ''} · "
        f"工具调用 {int(run.get('tool_calls') or 0)} 次 · "
        f"改动 {int(run.get('write_count') or 0)} 个文件 · "
        f"用时 {int(run.get('duration_seconds') or 0)} 秒",
    ]
    if brief:
        lines += ["", "简要过程：", brief[:2500]]
    if summary:
        lines += ["", "交付摘要：", summary[:4000]]
    if done_items:
        lines += ["", "已完成清单：" + "；".join(done_items)]
    if key_steps:
        lines += ["", "关键节点：" + "；".join(s["title"] for s in key_steps[:6] if s["title"])]
    if error:
        lines += ["", ("失败原因：" if status == "failed" else "异常提示：") + error[:800]]
    payload = {
        "status": status,
        "status_label": label,
        "run_id": int(run.get("id") or 0),
        "task_id": int(run.get("task_id") or 0),
        "mode": str(run.get("mode") or ""),
        "mode_label": str(run.get("mode_label") or ""),
        "progress": int(run.get("progress") or 0),
        "brief": brief[:4000],
        "summary": summary[:6000],
        "error": error[:800],
        "checklist_done": done_items,
        "steps": key_steps,
        "tool_calls": int(run.get("tool_calls") or 0),
        "write_count": int(run.get("write_count") or 0),
        "duration_seconds": int(run.get("duration_seconds") or 0),
        "needs_attention": status in ("failed", "cancelled"),
        "finished": True,
    }
    return "\n".join(lines), payload


def _watch_group_run(gid: int, message_id: int, run_id: int) -> None:
    """后台盯一次运行：进度回帖到群里，结束时把执行总结写回同一条消息。"""
    from workbench import runner

    deadline = time.monotonic() + 3 * 60 * 60
    last_status = ""
    last_progress = -1
    while time.monotonic() < deadline:
        try:
            run = runner.get_run(int(run_id), step_limit=400)
        except Exception as exc:
            _patch_message_payload(gid, message_id, {
                "status": "unknown", "status_label": "进度读取失败", "error": str(exc)[:300],
            })
            return
        status = str(run.get("status") or "")
        progress = int(run.get("progress") or 0)
        if status != last_status or abs(progress - last_progress) >= 10:
            _patch_message_payload(gid, message_id, {
                "status": status,
                "status_label": str(run.get("status_label") or status),
                "phase_label": str(run.get("phase_label") or ""),
                "progress": progress,
            })
            last_status, last_progress = status, progress
        if status in ("done", "failed", "cancelled"):
            text, payload = _execution_summary(run)
            # 执行完成：自动提交验收（doing → review）+ 双通道分发 run 事件
            review_note = ""
            try:
                from workbench import dispatch as dispatch_mod

                if status == "done" and run.get("mode") == "live" and dispatch_mod.auto_review_enabled():
                    reviewed = dispatch_mod.submit_auto_review(
                        int(run.get("task_id") or 0),
                        note=f"群讨论 #{gid} 群内执行完成（运行 #{run_id}），交付摘要："
                        + str(run.get("summary") or "")[:600],
                    )
                    if reviewed:
                        payload["auto_review"] = True
                        payload["task_status"] = reviewed.get("status")
                        payload["task_status_label"] = reviewed.get("status_label")
                        review_note = "任务已自动提交验收，等待产品验收。"
                        text += "\n\n" + review_note
                dispatch_mod.run_finished(run, source="group")
            except Exception as exc:
                print(f"[workbench] 群内执行验收分发跳过：{exc}", flush=True)
            try:
                complete_message(gid, int(message_id), "run", text, "", payload)
            except Exception:
                return
            with transaction() as conn:
                conn.execute(
                    "UPDATE discussion_runs SET summary_message_id=? WHERE run_id=? AND message_id=?",
                    (int(message_id), int(run_id), int(message_id)),
                )
            return
        time.sleep(2)
    _patch_message_payload(gid, message_id, {
        "status": "timeout", "status_label": "跟踪超时",
        "error": "执行跟踪超过 3 小时，请到「执行台」查看运行 " + str(int(run_id)),
    })


async def run_task_in_group(
    gid: int, task_id: int, mode: str = "auto", space: str = "", note: str = "",
) -> dict[str, Any]:
    """群里点「执行」：启动该任务的运行，并把进度/总结作为群消息回帖。

    只允许执行群里出现过的任务（关联任务或总结任务块），避免误跑别的任务。
    """
    from workbench import runner

    ensure_tables()
    group = get_group(int(gid))
    if group is None:
        raise KeyError(gid)
    task_id = int(task_id)
    allowed = {int(b["task"]["id"]) for b in task_blocks(int(gid))}
    if task_id not in allowed:
        raise ValueError("这条任务不在本群里，不能从群里发起执行")
    run = await asyncio.to_thread(
        runner.start, task_id, mode or "auto", space or None, extra=str(note or "")[:4000], interactive=True
    )
    run_id = int(run.get("id") or 0)
    item = await asyncio.to_thread(
        append, int(gid), int(group["current_round"]), "", "run",
        f"已在群里发起任务 #{task_id}「{str(run.get('title') or '')[:80]}」的执行"
        f"（运行 #{run_id} · {run.get('mode_label') or ''}）。"
        "执行结束后会把简要过程与交付摘要回帖到这条消息里。",
        "执行调度", "", "",
        {
            "status": str(run.get("status") or "queued"),
            "status_label": str(run.get("status_label") or "排队中"),
            "phase_label": str(run.get("phase_label") or ""),
            "progress": int(run.get("progress") or 0),
            "run_id": run_id,
            "task_id": task_id,
            "mode": str(run.get("mode") or ""),
            "mode_label": str(run.get("mode_label") or ""),
            "finished": False,
        },
    )
    with transaction() as conn:
        conn.execute(
            "INSERT INTO discussion_runs(discussion_id,task_id,run_id,message_id,created_at) "
            "VALUES(?,?,?,?,?)",
            (int(gid), task_id, run_id, int(item["id"]), _now()),
        )
    threading.Thread(
        target=_watch_group_run, args=(int(gid), int(item["id"]), run_id),
        name=f"wb-group-run-{run_id}", daemon=True,
    ).start()
    return {"message": item, "run": run}


def list_group_runs(gid: int, limit: int = 30) -> list[dict[str, Any]]:
    """群里发起过的执行记录（含 run 消息 id，前端可直接跳到那条消息）。"""
    ensure_tables()
    rows = connection().execute(
        "SELECT * FROM discussion_runs WHERE discussion_id=? ORDER BY id DESC LIMIT ?",
        (int(gid), max(1, min(int(limit or 30), 100))),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        for key in ("id", "discussion_id", "task_id", "run_id", "message_id", "summary_message_id"):
            d[key] = int(d.get(key) or 0)
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# 验收回帖：任务在群里执行过 → 验收结论（通过/打回）自动回帖到关联群
# ---------------------------------------------------------------------------

def post_review_back(task_id: int, action: str, task: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """验收结论回帖：找「关联了该任务的群」或「群里跑过该任务」的最近一个群，
    落一条 review 消息。打回（rejected）附一键重对齐提示。找不到群返回 None。"""
    ensure_tables()
    task_id = int(task_id)
    row = connection().execute(
        "SELECT d.* FROM discussions d "
        "WHERE d.task_id=? AND d.status='open' "
        "ORDER BY d.updated_at DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        row = connection().execute(
            "SELECT d.* FROM discussions d JOIN discussion_runs r ON r.discussion_id=d.id "
            "WHERE r.task_id=? AND d.status='open' "
            "ORDER BY r.id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    if row is None:
        return None
    group = _group(row)
    gid = int(group["id"])
    task = task or {}
    labels = {"accepted": "验收通过", "rejected": "验收打回", "submitted": "提交验收"}
    label = labels.get(action, action)
    if action == "accepted":
        content = (
            f"任务 #{task_id}「{str(task.get('title') or '')[:80]}」验收通过，已完成。\n"
            "验收说明：" + (str(task.get("review_note") or "")[:600] or "（无）")
        )
    elif action == "rejected":
        content = (
            f"任务 #{task_id}「{str(task.get('title') or '')[:80]}」验收打回，已回到「进行中」。\n"
            "验收意见：" + (str(task.get("review_note") or "")[:600] or "（无）")
        )
    else:
        content = f"任务 #{task_id}「{str(task.get('title') or '')[:80]}」已提交验收，等待产品验收。"
    payload = {
        "task_id": task_id, "action": action, "task_status": task.get("status"),
        "task_status_label": task.get("status_label"),
        "review_note": str(task.get("review_note") or "")[:2000],
        "needs_attention": action == "rejected",
    }
    return append(gid, int(group["current_round"]), "", "review", content, "验收回帖", "", "", payload)


# ---------------------------------------------------------------------------
# 调解卡：把分歧压缩成可点选的结构，人只做最后拍板
# ---------------------------------------------------------------------------

# 贪婪吃到最后一个 }}：JSON 自身以 } 结尾，标记处会出现 }}}
_MED_TAG = re.compile(r"\{\{mediation:(.*)\}\}", re.S)


def _parse_mediation(text: str) -> dict[str, Any] | None:
    """模型输出可能带围栏或多余文字，宽松解析后校验必需结构。"""
    found = _MED_TAG.search(text or "")
    raw = found.group(1) if found else (text or "")
    raw = re.sub(r"^\s*```(?:json)?|```\s*$", "", raw.strip(), flags=re.M).strip()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    positions = [p for p in (data.get("positions") or []) if isinstance(p, dict)]
    options = [o for o in (data.get("options") or []) if isinstance(o, dict) and o.get("key")]
    if not positions or not options:
        return None
    clean_positions = [
        {
            "person": str(p.get("person") or "")[:40],
            "role": str(p.get("role") or "")[:60],
            "claim": str(p.get("claim") or "")[:300],
            "evidence": str(p.get("evidence") or "")[:300],
        }
        for p in positions[:12]
    ]
    clean_options = [
        {
            "key": str(o["key"])[:16],
            "label": str(o.get("label") or o["key"])[:200],
            "pros": str(o.get("pros") or "")[:200],
            "cons": str(o.get("cons") or "")[:200],
        }
        for o in options[:6]
    ]
    divergences = [str(x)[:200] for x in (data.get("divergences") or []) if x][:8]
    return {
        "positions": clean_positions,
        "divergences": divergences,
        "options": clean_options,
        "recommendation": str(data.get("recommendation") or "")[:400],
        "source": "model",
    }


def _rule_mediation(gid: int, group: dict[str, Any], members: list[dict[str, Any]]) -> dict[str, Any]:
    """离线兜底：按发言人聚合最后一次观点，生成可点选选项。"""
    rows = connection().execute(
        "SELECT speaker,role_name,model,content FROM discussion_messages "
        "WHERE discussion_id=? AND kind IN ('speech','host','summary') ORDER BY id",
        (gid,),
    ).fetchall()
    by_person: dict[str, dict[str, Any]] = {}
    for row in rows:
        who = row["speaker"] or "未知"
        by_person[who] = {
            "person": who,
            "role": row["role_name"] or "",
            "claim": str(row["content"] or "").strip()[:220],
            "evidence": "依据：本人在群内的发言（离线模式未调用工具核实）",
        }
    positions = list(by_person.values()) or [
        {"person": m["name"], "role": m.get("role_name", ""), "claim": "（本轮未发言）", "evidence": ""}
        for m in members
    ]
    options = []
    for i, p in enumerate(positions[:4]):
        options.append({
            "key": f"O{i + 1}",
            "label": f"采纳{p['person']}的意见",
            "pros": f"保留{p.get('role') or p['person']}的视角",
            "cons": "其他角色的依据未被纳入",
        })
    options.append({
        "key": "O0", "label": "综合各方意见，另定折中方案",
        "pros": "兼顾多角色视角", "cons": "需后续细化执行口径",
    })
    divergences = [
        f"{positions[i]['person']} 与 {positions[i + 1]['person']} 的关注点不同，需确认取舍"
        for i in range(min(len(positions) - 1, 3))
    ] or ["参与发言人数不足，依据有限"]
    return {
        "positions": positions, "divergences": divergences, "options": options,
        "recommendation": "离线模式生成：请人工选择结论；开闸后可重新生成模型版调解卡",
        "source": "rules",
    }


async def generate_mediation(gid: int) -> dict[str, Any]:
    """生成调解卡：模型可用就让它结构化归纳，否则用规则拼装兜底。"""
    ensure_tables()
    async with _lock_for(gid):
        group = await asyncio.to_thread(get_group, gid)
        if group is None:
            raise KeyError(gid)
        members = await asyncio.to_thread(list_members, gid)
        if len(members) < 2:
            raise ValueError("群成员不足 2 人")
        host = next((m for m in members if m["person_id"] == group["host_pid"]), members[0])
        agent = await asyncio.to_thread(persona.agent_for, host["person_id"])

        payload: dict[str, Any] | None = None
        if agent is not None and agent.llm_ready:
            history = await asyncio.to_thread(transcript, gid, 60)
            hint = (
                "你是中立调解人。基于以下群讨论记录，输出一张调解卡。"
                "严格只输出一个 JSON 对象，并用 {{mediation:...}} 包裹，不要其他文字：\n"
                '{"positions":[{"person":"姓名","role":"角色","claim":"主张","evidence":"依据"}],'
                '"divergences":["分歧点1","分歧点2"],'
                '"options":[{"key":"A","label":"方案名","pros":"优点","cons":"代价"}],'
                '"recommendation":"建议"}\n'
                "要求：positions 覆盖所有发言人；options 给 2-4 个互斥选项，key 为短标识；"
                "不要杜撰记录里没有的事实。\n\n群讨论记录：\n" + (history or "（暂无发言）")
            )
            try:
                res = await agent._handle_llm(hint)
                text = res.get("reply", "") if isinstance(res, dict) else str(res)
                payload = _parse_mediation(text)
            except Exception:
                payload = None
        if payload is None:
            payload = await asyncio.to_thread(_rule_mediation, gid, group, members)

        item = await asyncio.to_thread(
            append, gid, int(group["current_round"]), host["person_id"], "mediation",
            "调解卡已生成，请点选结论", host["name"], host["role_name"],
            host.get("model", "") if payload.get("source") == "model" else "离线规则",
            payload,
        )
        return {"message": item}


def _last_mediation(gid: int) -> dict[str, Any] | None:
    row = connection().execute(
        "SELECT * FROM discussion_messages WHERE discussion_id=? AND kind='mediation' ORDER BY id DESC LIMIT 1",
        (gid,),
    ).fetchone()
    return _message(row) if row else None


async def decide(gid: int, key: str, note: str = "") -> dict[str, Any]:
    """人工点选调解卡里的一个选项，落裁决消息并关群。"""
    ensure_tables()
    async with _lock_for(gid):
        group = await asyncio.to_thread(get_group, gid)
        if group is None:
            raise KeyError(gid)
        if group["status"] == "closed":
            raise ValueError("讨论已结束，无需再裁决")
        card = await asyncio.to_thread(_last_mediation, gid)
        if card is None:
            raise ValueError("还没有调解卡，请先生成")
        options = (card.get("payload") or {}).get("options") or []
        option = next((o for o in options if str(o.get("key")) == str(key)), None)
        if option is None:
            raise ValueError("这个选项不在调解卡里")
        note = (note or "").strip()[:500]
        item = await asyncio.to_thread(
            append, gid, int(group["current_round"]), "", "verdict",
            f"人工结论：{option.get('label', '')}" + (f"（{note}）" if note else ""),
            "人工裁决", "", "",
            {"option": option, "note": note, "decided_by": "人工"},
        )
        await asyncio.to_thread(_close, gid)
        return {"message": item, "status": "closed"}
