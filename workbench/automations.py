"""自动化任务：定时规则 + 服务端真实到点执行 + 运行历史。

调度模型（sched_kind / sched_value）：

- ``interval``  每 N 分钟（1~10080）；
- ``once``      指定本地日期和时间，只执行一次；
- ``weekdays``  周一至周五 HH:MM；
- ``daily``     每天 HH:MM；
- ``weekly``    周一~周日 HH:MM（也接受 1~7 + HH:MM）；
- ``cron``      标准 5 字段表达式（croniter）。

daily / weekly 内部换算成 cron，统一用 croniter 计算下次触发；interval 直接
now + N。``next_run_at`` 存本地墙钟 ``YYYY-MM-DD HH:MM`` 定宽字符串，可直接
字典序比较（跟随 repo.py「日历语义用本地时间」的约定）；落库时间戳仍用
UTC ISO。停机期间错过的调度因为 ``next_run_at <= now`` 会补跑一次后立刻
前移，天然实现「最多补跑最近一次」。

执行模式（exec_mode）：

- ``offline``  engine.handle(use_llm=False) 走规则解析 + 工具，零费用；
- ``auto``     建 source=automation 的真实任务跑 runner 实际执行
  （模型不可用记 skipped，不静默降级 dry）。

审批完全复用 runner 的 smart 策略：低风险自动放行、高风险挂审批卡 +
通知、超时默认拒绝——本模块不做任何新的自动批准。
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from croniter import croniter

from workbench import dbio
from workbench.config import settings
from workbench.db import audit, connection, transaction

SCHED_KINDS = ("once", "interval", "daily", "weekdays", "weekly", "cron")
EXEC_MODES = ("offline", "auto")
RUN_STATUSES = ("ok", "failed", "skipped")

_KIND_TEXT = {"interval": "间隔", "daily": "每天", "weekly": "每周", "cron": "cron"}
_MODE_TEXT = {"offline": "离线指令", "auto": "实际执行", "builtin": "内置任务"}
_WEEK_MAP = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7,
             "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7}
_WEEK_NAME = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "日"}

# 全局只保留最近 N 条运行历史，防止 automation_runs 无限膨胀
RETENTION_RUNS = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS automations(
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          VARCHAR(100) NOT NULL,
  prompt        TEXT NOT NULL,
  sched_kind    VARCHAR(16) NOT NULL DEFAULT 'daily',
  sched_value   VARCHAR(64) NOT NULL DEFAULT '09:00',
  exec_mode     VARCHAR(16) NOT NULL DEFAULT 'offline',
  kind          VARCHAR(16) NOT NULL DEFAULT 'user',
  handler       VARCHAR(64) NOT NULL DEFAULT '',
  enabled       INTEGER NOT NULL DEFAULT 1,
  ended_at      VARCHAR(40) NOT NULL DEFAULT '',
  last_run_at   VARCHAR(40) NOT NULL DEFAULT '',
  next_run_at   VARCHAR(20) NOT NULL DEFAULT '',
  last_status   VARCHAR(16) NOT NULL DEFAULT '',
  last_run_id   INTEGER NOT NULL DEFAULT 0,
  last_task_id  INTEGER NOT NULL DEFAULT 0,
  last_error    VARCHAR(400) NOT NULL DEFAULT '',
  run_count     INTEGER NOT NULL DEFAULT 0,
  created_at    VARCHAR(40) NOT NULL,
  updated_at    VARCHAR(40) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_automations_enabled ON automations(enabled);
CREATE TABLE IF NOT EXISTS automation_runs(
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  automation_id   INTEGER NOT NULL,
  automation_name VARCHAR(100) NOT NULL DEFAULT '',
  trigger_kind    VARCHAR(16) NOT NULL DEFAULT 'schedule',
  exec_mode       VARCHAR(16) NOT NULL DEFAULT 'offline',
  status          VARCHAR(16) NOT NULL DEFAULT 'ok',
  detail          VARCHAR(2000) NOT NULL DEFAULT '',
  task_id         INTEGER NOT NULL DEFAULT 0,
  run_id          INTEGER NOT NULL DEFAULT 0,
  duration_ms     INTEGER NOT NULL DEFAULT 0,
  created_at      VARCHAR(40) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_autoruns_auto ON automation_runs(automation_id);
"""

EDITABLE_FIELDS = ("name", "prompt", "sched_kind", "sched_value", "exec_mode", "enabled")

_ready_gen = -1
# tick 防重入（habits 同款：跳过而不是排队）；fire 防同一条并发重入；
# 建表 / 播种 / update 串行化——并发线程的 check-then-insert 会产生重复系统行
_tick_lock = threading.Lock()
_fire_guard = threading.Lock()
_firing: set[int] = set()
_schema_lock = threading.Lock()
_update_lock = threading.Lock()


# 内置定时收编：handler → 展示名。执行逻辑走 _run_builtin，不改原模块行为。
BUILTIN_HANDLERS: dict[str, str] = {
    "feishu_docs_auto": "飞书云文档自动写入",
    "habits_distill": "习惯提炼",
}

# 旧库补列（SQLite/MySQL 通用 VARCHAR 写法；新建表时 _SCHEMA 已包含）
_AUTOMATION_NEW_COLUMNS = (
    ("ended_at", "VARCHAR(40) NOT NULL DEFAULT ''"),
    ("kind", "VARCHAR(16) NOT NULL DEFAULT 'user'"),
    ("handler", "VARCHAR(64) NOT NULL DEFAULT ''"),
)


def ensure_tables() -> None:
    """进程内只建一次表：远程 MySQL 上每次 executescript 都要一次往返。"""
    global _ready_gen
    gen = dbio.generation()
    if _ready_gen == gen:
        return
    with _schema_lock:
        if _ready_gen == gen:  # 等锁期间别的线程可能已完成
            return
        conn = connection()
        conn.executescript(_SCHEMA)
        existing = {row["name"] for row in conn.table_info("automations")}
        for name, ddl in _AUTOMATION_NEW_COLUMNS:
            if name not in existing:
                conn.execute(f"ALTER TABLE automations ADD COLUMN {name} {ddl}")
        conn.commit()
        _seed_system()
        _ready_gen = gen


def _seed_system() -> None:
    """把内置定时收编为系统自动化行；幂等——已存在的行不回写（保留用户的暂停态）。"""
    try:
        from workbench import feishu_docs

        feishu_cfg = feishu_docs.auto_config()
        feishu_interval = int(feishu_cfg.get("interval_min") or 30)
        feishu_enabled = bool(feishu_cfg.get("enabled"))
    except Exception:
        feishu_interval, feishu_enabled = 30, False
    habits_interval = max(1, int(settings.habits_cron_min or 30))
    habits_enabled = settings.habits_cron_min > 0
    seeds = (
        ("feishu_docs_auto", feishu_interval, feishu_enabled),
        ("habits_distill", habits_interval, habits_enabled),
    )
    now = _now_utc()
    for handler, interval, enabled in seeds:
        exists = connection().execute(
            "SELECT id FROM automations WHERE handler=? AND kind='system'", (handler,)
        ).fetchone()
        if exists:
            continue
        with transaction() as tx:
            tx.execute(
                "INSERT INTO automations(name,prompt,sched_kind,sched_value,exec_mode,"
                "kind,handler,enabled,next_run_at,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    BUILTIN_HANDLERS[handler], "（系统内置任务）", "interval", str(interval),
                    "builtin", "system", handler, 1 if enabled else 0,
                    _local_stamp(datetime.now() + timedelta(minutes=interval)) if enabled else "",
                    now, now,
                ),
            )


# ---------------------------------------------------------------------------
# 时间与调度
# ---------------------------------------------------------------------------
def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _local_stamp(moment: datetime | None = None) -> str:
    """本地墙钟定宽字符串，用于 next_run_at 的字典序比较与展示。"""
    return (moment or datetime.now()).strftime("%Y-%m-%d %H:%M")


def now_local() -> str:
    """当前服务器本地时间（页面展示用）。"""
    return _local_stamp()


def parse_schedule(kind: str, value: str) -> str:
    """校验并归一化调度规则；非法直接抛 ValueError（页面 / CLI 都能拿到原因）。"""
    kind = (kind or "").strip()
    value = (value or "").strip()
    if kind == "interval":
        try:
            minutes = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("间隔分钟数必须是整数，例如 30") from exc
        if not 1 <= minutes <= 10080:
            raise ValueError("间隔分钟数需在 1~10080 之间（最多一周）")
        return str(minutes)
    if kind == "once":
        try:
            return _local_stamp(datetime.strptime(value.replace("T", " "), "%Y-%m-%d %H:%M"))
        except ValueError as exc:
            raise ValueError("请选择有效的日期和时间") from exc
    if kind in ("daily", "weekdays"):
        matched = re.fullmatch(r"(\d{1,2}):(\d{2})", value)
        if not matched:
            raise ValueError("每天触发的格式应为 HH:MM，例如 09:30")
        hour, minute = int(matched.group(1)), int(matched.group(2))
        if hour > 23 or minute > 59:
            raise ValueError("时间超出范围：小时 0~23，分钟 0~59")
        return f"{hour:02d}:{minute:02d}"
    if kind == "weekly":
        matched = re.fullmatch(r"周?([一二三四五六日天1-7])\s*(\d{1,2}):(\d{2})", value)
        if not matched:
            raise ValueError("每周触发的格式应为 周一 09:30（或 1 09:30）")
        weekday = _WEEK_MAP.get(matched.group(1))
        hour, minute = int(matched.group(2)), int(matched.group(3))
        if weekday is None or hour > 23 or minute > 59:
            raise ValueError("时间或星期超出范围：周 1~7，小时 0~23，分钟 0~59")
        return f"{weekday} {hour:02d}:{minute:02d}"
    if kind == "cron":
        if len(value.split()) != 5:
            raise ValueError("cron 表达式需要 5 个字段：分 时 日 月 周")
        try:
            croniter(value, datetime.now()).get_next(datetime)
        except Exception as exc:  # croniter 的各类 BadFormat/BadOffsetError
            raise ValueError(f"cron 表达式无效：{exc}") from exc
        return value
    raise ValueError(f"调度类型只能是 {'/'.join(SCHED_KINDS)}")


def _cron_expr(kind: str, value: str) -> str:
    if kind in ("daily", "weekdays"):
        hour, minute = value.split(":")
        days = "1-5" if kind == "weekdays" else "*"
        return f"{int(minute)} {int(hour)} * * {days}"
    if kind == "weekly":
        weekday, clock = value.split(" ", 1)
        hour, minute = clock.split(":")
        return f"{int(minute)} {int(hour)} * * {int(weekday)}"
    return value


def compute_next(kind: str, value: str, after: datetime | None = None) -> str:
    """下一次触发时间（本地墙钟字符串）。after 缺省为现在；接受未归一化的原始输入。"""
    kind = (kind or "").strip()
    value = parse_schedule(kind, value)  # 先归一化，兼容「周一 08:00」这类原始写法
    base = after or datetime.now()
    if kind == "once":
        if value <= _local_stamp(base):
            raise ValueError("单次任务的执行时间须晚于当前时间")
        return value
    if kind == "interval":
        return _local_stamp(base + timedelta(minutes=int(value)))
    iterator = croniter(_cron_expr(kind, value), base.replace(second=0, microsecond=0))
    return _local_stamp(iterator.get_next(datetime))


def preview(kind: str, value: str, count: int = 3) -> list[str]:
    """未来 count 次触发时间，页面保存前预览用。"""
    kind = (kind or "").strip()
    value = parse_schedule(kind, value)
    if kind == "once":
        return [compute_next(kind, value)]
    results: list[str] = []
    if kind == "interval":
        moment = datetime.now()
        for _ in range(max(1, min(int(count), 10))):
            moment = moment + timedelta(minutes=int(value))
            results.append(_local_stamp(moment))
        return results
    base = datetime.now().replace(second=0, microsecond=0)
    iterator = croniter(_cron_expr(kind, value), base)
    for _ in range(max(1, min(int(count), 10))):
        results.append(_local_stamp(iterator.get_next(datetime)))
    return results


def sched_text(kind: str, value: str) -> str:
    """规则的友好描述，页面直接展示。"""
    kind, value = (kind or "").strip(), (value or "").strip()
    if kind == "interval":
        return f"每 {value} 分钟"
    if kind == "once":
        return f"仅一次 · {value}"
    if kind == "weekdays":
        return f"工作日 {value}"
    if kind == "daily":
        return f"每天 {value}"
    if kind == "weekly":
        weekday, clock = value.split(" ", 1)
        return f"每周{_WEEK_NAME.get(int(weekday), weekday)} {clock}"
    return f"cron：{value}"


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def _from_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["enabled"] = int(data.get("enabled") or 0)
    data["run_count"] = int(data.get("run_count") or 0)
    data["sched_text"] = sched_text(data.get("sched_kind", ""), data.get("sched_value", ""))
    data["mode_text"] = _MODE_TEXT.get(data.get("exec_mode", ""), data.get("exec_mode", ""))
    data["running"] = data["id"] in _firing
    data["state"] = "ended" if data.get("ended_at") else ("active" if data["enabled"] else "paused")
    return data


def _clean(payload: dict[str, Any], partial: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not partial or "name" in payload:
        name = (payload.get("name") or "").strip()
        if not name:
            raise ValueError("自动化名称不能为空")
        out["name"] = name[:100]
    if not partial or "prompt" in payload:
        prompt = (payload.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("提示词不能为空")
        if len(prompt) > 4000:
            raise ValueError("提示词过长（上限 4000 字）")
        out["prompt"] = prompt
    kind_changed = not partial or "sched_kind" in payload
    if kind_changed:
        kind = (payload.get("sched_kind") or "daily").strip()
        if kind not in SCHED_KINDS:
            raise ValueError(f"调度类型只能是 {'/'.join(SCHED_KINDS)}")
        out["sched_kind"] = kind
    if not partial or "sched_value" in payload:
        kind = out.get("sched_kind") or (payload.get("sched_kind") or "daily")
        out["sched_value"] = parse_schedule(kind, payload.get("sched_value") or "")
    if not partial or "exec_mode" in payload:
        mode = (payload.get("exec_mode") or "offline").strip()
        if mode not in EXEC_MODES:
            raise ValueError(f"执行模式只能是 {'/'.join(EXEC_MODES)}")
        out["exec_mode"] = mode
    if not partial or "enabled" in payload:
        out["enabled"] = 1 if payload.get("enabled", True) else 0
    return out


def create(payload: dict[str, Any]) -> dict[str, Any]:
    ensure_tables()
    data = _clean(payload)
    # 与暂停语义一致：禁用状态不给 next_run_at
    data["next_run_at"] = (
        compute_next(data["sched_kind"], data["sched_value"]) if data["enabled"] else ""
    )
    data["created_at"] = _now_utc()
    data["updated_at"] = _now_utc()
    with transaction() as tx:
        cur = tx.execute(
            "INSERT INTO automations(name,prompt,sched_kind,sched_value,exec_mode,enabled,"
            "next_run_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                data["name"], data["prompt"], data["sched_kind"], data["sched_value"],
                data["exec_mode"], data["enabled"], data["next_run_at"],
                data["created_at"], data["updated_at"],
            ),
        )
        auto_id = int(cur.lastrowid or 0)
    audit("automation_create", "write", {"id": auto_id, "name": data["name"]}, True, "", actor="web")
    return get(auto_id)


def get(auto_id: int) -> dict[str, Any]:
    ensure_tables()
    row = connection().execute(
        "SELECT * FROM automations WHERE id=?", (int(auto_id),)
    ).fetchone()
    if not row:
        raise KeyError(f"自动化 #{auto_id} 不存在")
    return _from_row(row)


def list_automations(include_disabled: bool = True) -> list[dict[str, Any]]:
    ensure_tables()
    sql = "SELECT * FROM automations"
    if not include_disabled:
        sql += " WHERE enabled=1"
    sql += " ORDER BY id"
    return [_from_row(row) for row in connection().execute(sql).fetchall()]


def update(auto_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    # 进程内串行化：与 tick 的 next_run_at 回写互斥，避免读-改-写互相覆盖
    # （刚跑完的任务被立即重复派发 / once 行已清空的 next_run_at 被复活）。
    with _update_lock:
        return _update_locked(auto_id, payload)


def _update_locked(auto_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    ensure_tables()
    current = get(auto_id)
    if current.get("kind") == "system":
        # 系统内置行只开放间隔与启停：名称 / 指令 / 调度类型 / 模式不可改。
        # 间隔上限对齐各内置任务的自身限制：飞书写入 ≤1440（feishu_docs 钳位）、
        # 习惯提炼 ≥10（maybe_refresh 自带 10 分钟防抖，更密会被跳过）。
        payload = {k: v for k, v in dict(payload).items() if k in ("sched_value", "enabled")}
        if "sched_value" in payload:
            payload["sched_value"] = parse_schedule("interval", str(payload["sched_value"]))
            if current.get("handler") == "feishu_docs_auto":
                payload["sched_value"] = str(max(1, min(int(payload["sched_value"]), 1440)))
            elif current.get("handler") == "habits_distill":
                payload["sched_value"] = str(max(10, int(payload["sched_value"])))
    # 用当前行补齐未传字段：只 PATCH sched_value 时按它真实的 sched_kind 解析，
    # 否则会按默认 daily 误报格式错误。系统行不参与 exec_mode / prompt 校验
    # （它们的值是 builtin / 占位文本，不在用户可选集合里）。
    editable = [k for k in EDITABLE_FIELDS
                if not (current.get("kind") == "system" and k in ("exec_mode", "prompt"))]
    merged = {k: current.get(k) for k in editable}
    merged.update({k: v for k, v in payload.items() if k in editable})
    data = _clean(merged, partial=True)
    sched_changed = any(data[k] != current[k] for k in ("sched_kind", "sched_value"))
    if payload.get("ended"):
        data.update(enabled=0, ended_at=_now_utc())
    elif data["enabled"] or sched_changed:
        data["ended_at"] = ""
    turned_on = data.get("enabled") == 1 and not current["enabled"]
    turned_off = data.get("enabled") == 0
    if turned_off:
        data["next_run_at"] = ""
    elif sched_changed or turned_on:
        data["next_run_at"] = compute_next(
            data.get("sched_kind") or current["sched_kind"],
            data.get("sched_value") or current["sched_value"],
        )
    data["updated_at"] = _now_utc()
    assigns = ", ".join(f"{key}=?" for key in data)
    with transaction() as tx:
        tx.execute(
            f"UPDATE automations SET {assigns} WHERE id=?",
            tuple(data.values()) + (int(auto_id),),
        )
    audit(
        "automation_update", "write",
        {"id": int(auto_id), "fields": sorted(data.keys())},
        True, "", actor="web",
    )
    # 飞书系统行的间隔 / 启停写穿到 feishu_docs 自己的 KV：能力页配置保持一致，
    # auto_tick 内部的间隔门以 KV 为准，两处永远同步。
    if current.get("kind") == "system" and current.get("handler") == "feishu_docs_auto":
        try:
            from workbench import feishu_docs

            feishu_docs.set_auto({
                "enabled": bool(data.get("enabled", current["enabled"])),
                "interval_min": int(data.get("sched_value") or current["sched_value"] or 30),
            })
        except Exception as exc:
            print(f"[workbench] 飞书自动写入配置同步失败：{exc}", flush=True)
    return get(auto_id)


def remove(auto_id: int) -> bool:
    ensure_tables()
    current = get(auto_id)
    if current.get("kind") == "system":
        raise ValueError("系统内置自动化不可删除，可暂停或调整间隔。")
    with transaction() as tx:
        tx.execute("DELETE FROM automations WHERE id=?", (int(auto_id),))
    audit("automation_delete", "write", {"id": int(auto_id), "name": current["name"]}, True, "", actor="web")
    return True


def sync_system_schedule(handler: str, interval_min: int, enabled: bool) -> None:
    """内置模块反向同步系统行（直接改行，不触发回调，避免互相递归）。

    例如能力页改飞书写入间隔 / 开关时，自动化页的系统行保持一致。
    """
    ensure_tables()
    interval = parse_schedule("interval", str(max(1, int(interval_min))))
    row = connection().execute(
        "SELECT id FROM automations WHERE handler=? AND kind='system'", (handler,)
    ).fetchone()
    if not row:
        return
    with transaction() as tx:
        tx.execute(
            "UPDATE automations SET sched_value=?, enabled=?, next_run_at=?, updated_at=? WHERE id=?",
            (
                interval, 1 if enabled else 0,
                _local_stamp(datetime.now() + timedelta(minutes=int(interval))) if enabled else "",
                _now_utc(), int(row["id"]),
            ),
        )


def runs_history(auto_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
    ensure_tables()
    sql = "SELECT * FROM automation_runs"
    args: list[Any] = []
    if auto_id is not None:
        sql += " WHERE automation_id=?"
        args.append(int(auto_id))
    limit = max(1, min(int(limit or 50), 200))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return [dict(row) for row in connection().execute(sql, tuple(args)).fetchall()]


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------
def _fire_offline(row: dict[str, Any], note: str = "") -> tuple[str, str]:
    """离线路径：规则解析 + 工具，零费用。独立会话 automation:{id}，不污染聊天记录。"""
    from workbench import engine

    prompt = row["prompt"]
    if (note or "").strip():
        suffix = f"\n\n本次补充要求：{note.strip()[:2000]}"
        # 合并后必须 ≤ engine 的 4000 字上限：超限会被拒且 error 为空，假成功
        prompt = prompt[: max(0, 4000 - len(suffix))] + suffix
    result = asyncio.run(
        engine.handle(prompt, session_id=f"automation:{row['id']}", use_llm=False)
    )
    if result.error or any(not a.get("ok", True) for a in result.actions):
        return "failed", f"{result.error}\n{result.reply}"[:1900]
    # engine 对超长指令返回「指令过长」但不带 error——兜底识别，绝不假成功
    if "指令过长" in result.reply:
        return "failed", "指令过长（上限 4000 字），请缩短提示词或补充要求"[:1900]
    try:
        _trim_session(f"automation:{row['id']}")
    except Exception:
        pass
    return "ok", (result.reply or "（无输出）")[:1900]


def _trim_session(session_id: str, keep: int = 10) -> None:
    """automation:{id} 会话只留最近 keep 条消息：engine.handle 每次触发写 2 条，
    不修剪的话 messages 表无限增长，还会挤占习惯统计的采样窗口。"""
    row = connection().execute(
        "SELECT id FROM messages WHERE session_id=? ORDER BY id DESC LIMIT 1 OFFSET ?",
        (session_id, keep),
    ).fetchone()
    if row:
        with transaction() as tx:
            tx.execute(
                "DELETE FROM messages WHERE session_id=? AND id <= ?",
                (session_id, int(row["id"])),
            )


def _fire_live(row: dict[str, Any], note: str = "") -> tuple[str, str, int, int]:
    """实际执行路径：建真实任务 → runner.start → 阻塞等结束。note 作为本次补充指令注入。"""
    from workbench import repo as repo_mod
    from workbench import runner

    ready, why = runner._live_ready()
    if not ready:
        return "skipped", f"模型不可用：{why}", 0, 0
    task = repo_mod.create_task(
        title=f"[定时] {row['name']}",
        description=row["prompt"],
        source="automation",
        tags=["自动化"],
    )
    try:
        run = runner.start(task["id"], mode="live", extra=(note or "").strip()[:4000])
    except runner.RunError as exc:
        # live 锁被占 / 同任务已在跑：记跳过并清掉刚建的空任务
        try:
            repo_mod.delete_task(task["id"])
        except Exception:
            pass
        return "skipped", f"无法启动运行：{exc}", 0, 0
    run_id = int(run["id"])
    timeout = max(60, int(settings.automations_timeout))
    final = runner.wait(run_id, timeout=timeout)
    if final["status"] in ("queued", "running"):
        # 等待超时：运行还活着，必须取消，否则它会继续烧 token，下个周期还会叠加
        try:
            runner.cancel(run_id)
        except Exception:
            pass
        return ("skipped",
                f"运行超过 {timeout}s 未结束（状态 {final['status']}），已请求取消；"
                f"运行 #{run_id} 在后台收尾",
                task["id"], run_id)
    if final["status"] == "done":
        try:
            repo_mod.update_task(task["id"], status="done")
        except Exception:
            pass
        summary = final.get("summary") or final.get("brief") or "运行完成"
        return "ok", str(summary)[:1900], task["id"], run_id
    reason = final.get("error") or f"运行结束状态：{final['status']}"
    return "failed", str(reason)[:1900], task["id"], run_id


def fire(auto_id: int, trigger: str = "schedule", note: str = "") -> dict[str, Any]:
    """立即触发一次（tick 到点 / 手动执行共用），返回这条运行历史记录。

    note 是「本次补充要求」：offline 拼进指令，auto 走 runner 的 extra 注入，
    让同一条自动化可以反复带不同要求执行。
    """
    ensure_tables()
    row = get(auto_id)
    key = int(auto_id)
    with _fire_guard:
        if key in _firing:
            return {"automation_id": key, "status": "skipped",
                    "detail": "上一次触发还在执行中", "trigger_kind": trigger}
        _firing.add(key)
    try:
        if trigger == "schedule" and not _claim_due(row):
            return {"automation_id": key, "status": "skipped", "detail": "已暂停或本次已派发",
                    "trigger_kind": trigger}
        return _execute(row, trigger, note)
    finally:
        with _fire_guard:
            _firing.discard(key)


def _claim_due(row: dict[str, Any]) -> bool:
    """在执行副作用前按到期时间原子领取，避免多实例重复派发。"""
    now = datetime.now()
    if not row["enabled"] or not row["next_run_at"] or row["next_run_at"] > _local_stamp(now):
        return False
    once = row["sched_kind"] == "once"
    next_at = "" if once else compute_next(row["sched_kind"], row["sched_value"], after=now)
    with transaction() as tx:
        cursor = tx.execute(
            "UPDATE automations SET next_run_at=?, enabled=?, ended_at=? "
            "WHERE id=? AND enabled=1 AND next_run_at=? AND updated_at=?",
            (next_at, 0 if once else 1, _now_utc() if once else "",
             row["id"], row["next_run_at"], row["updated_at"]),
        )
        return cursor.rowcount == 1


def _execute(row: dict[str, Any], trigger: str, note: str) -> dict[str, Any]:
    started = time.perf_counter()
    status, detail, task_id, run_id = "ok", "", 0, 0
    try:
        if row["exec_mode"] == "builtin":
            status, detail = _run_builtin(str(row["handler"] or ""))
        elif row["exec_mode"] == "auto":
            status, detail, task_id, run_id = _fire_live(row, note)
        else:
            status, detail = _fire_offline(row, note)
    except Exception as exc:  # 单条自动化失败不拖垮整个调度巡检
        status, detail = "failed", f"{type(exc).__name__}: {exc}"[:1500]
    duration_ms = int((time.perf_counter() - started) * 1000)
    return _record(row, trigger, status, detail, task_id, run_id, duration_ms)


def _record(
    row: dict[str, Any],
    trigger: str,
    status: str,
    detail: str,
    task_id: int,
    run_id: int,
    duration_ms: int,
) -> dict[str, Any]:
    """只回写结果，手动执行和耗时任务收尾都不能覆盖现有的调度时间。"""
    auto_id = int(row["id"])
    created_at = _now_utc()
    with transaction() as tx:
        cur = tx.execute(
            "INSERT INTO automation_runs(automation_id,automation_name,trigger_kind,exec_mode,"
            "status,detail,task_id,run_id,duration_ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                auto_id, row["name"][:100], trigger, row["exec_mode"], status,
                detail[:2000], int(task_id), int(run_id), int(duration_ms), created_at,
            ),
        )
        history_id = int(cur.lastrowid or 0)
        tx.execute(
            "UPDATE automations SET last_run_at=?, last_status=?, "
            "last_run_id=?, last_task_id=?, last_error=?, run_count=run_count+1, "
            "updated_at=? WHERE id=?",
            (
                _local_stamp(), status, int(run_id), int(task_id),
                detail[:400] if status == "failed" else "", _now_utc(), auto_id,
            ),
        )
        current = tx.execute("SELECT next_run_at FROM automations WHERE id=?", (auto_id,)).fetchone()
        next_at = current["next_run_at"] if current else ""
    audit(
        "automation_fire", "write",
        {"id": auto_id, "name": row["name"], "trigger": trigger, "mode": row["exec_mode"]},
        status == "ok", detail[:300], actor=f"automation:{auto_id}",
    )
    try:
        _prune()  # 手动/CLI 触发也顺手清理，别只依赖 tick
    except Exception:
        pass
    if status == "failed":
        try:
            from workbench import notify as notify_mod

            notify_mod.emit("run", f"自动化「{row['name']}」失败", detail[:200])
        except Exception:
            pass
    return {
        "id": history_id,
        "automation_id": auto_id,
        "automation_name": row["name"],
        "trigger_kind": trigger,
        "exec_mode": row["exec_mode"],
        "status": status,
        "detail": detail[:2000],
        "task_id": int(task_id),
        "run_id": int(run_id),
        "duration_ms": int(duration_ms),
        "created_at": created_at,
        "next_run_at": next_at,
    }


def _prune() -> None:
    """运行历史只留最近 RETENTION_RUNS 条（MySQL 不支持 LIMIT 子查询，用游标 id）。"""
    row = connection().execute(
        f"SELECT id FROM automation_runs ORDER BY id DESC LIMIT 1 OFFSET {RETENTION_RUNS}"
    ).fetchone()
    if row:
        with transaction() as tx:
            tx.execute("DELETE FROM automation_runs WHERE id <= ?", (int(row["id"]),))


def _run_builtin(handler: str) -> tuple[str, str]:
    """系统内置定时：调用原模块逻辑并归一化结果，不改其内部行为（last_tick 门、
    内容去重、锁与防抖全部保持原样）。"""
    if handler == "feishu_docs_auto":
        from workbench import feishu_docs

        data = feishu_docs.auto_tick(force=False)
        skipped = str(data.get("skipped") or "")
        if skipped:
            return "skipped", f"未执行：{skipped}"
        if not data.get("ok"):
            return "failed", str(data.get("error") or "飞书写入失败")
        results = data.get("results") or {}
        failed = [
            f"{kind}:失败 {item.get('error')}"
            for kind, item in results.items()
            if not item.get("ok") and item.get("error")
        ]
        if failed:
            return "failed", "；".join(failed)[:1900]
        parts = []
        for kind, item in results.items():
            if item.get("ok"):
                parts.append(f"{kind}:已同步「{item.get('title', '')}」")
            else:
                parts.append(f"{kind}:{item.get('skipped') or '跳过'}")
        return "ok", ("；".join(parts)[:1900] or "本次没有需要同步的内容")
    if handler == "habits_distill":
        from workbench import habits

        # force=False：保留 maybe_refresh 自带的 10 分钟防抖——系统行间隔被调到
        # 很小时，不至于每次心跳都做一次全库扫描提炼。
        done = habits.maybe_refresh(force=False)
        if done:
            return "ok", "已完成习惯提炼"
        return "skipped", "本次未提炼（可能刚提炼过、工作树未开启或提炼正在进行）"
    return "skipped", f"未知内置处理器：{handler}"


def _fire_bg(auto_id: int, name: str) -> None:
    """tick 的并行触发工作体：每条到点的自动化一个线程，互不阻塞。"""
    try:
        fire(auto_id, "schedule")
    except Exception as exc:
        print(f"[workbench] 自动化 #{auto_id} {name} 触发失败：{exc}", flush=True)


def tick() -> dict[str, Any]:
    """调度巡检心跳（web.py 每 20 秒调一次）：把到点的自动化并行派发执行。

    不在心跳线程里等执行结束（auto 模式可能跑几十分钟，串行会拖垮其它调度）；
    _fire_bg 内部有 _firing 去重，同一 automation 不会并发重入。
    """
    if not settings.automations_enabled:
        return {"disabled": True}
    if not _tick_lock.acquire(blocking=False):
        return {"skipped": "上一次巡检还在执行"}
    try:
        ensure_tables()
        due = connection().execute(
            "SELECT id, name FROM automations "
            "WHERE enabled=1 AND next_run_at != '' AND next_run_at <= ? ORDER BY id",
            (_local_stamp(),),
        ).fetchall()
        dispatched: list[dict[str, Any]] = []
        for item in due:
            auto_id = int(item["id"])
            threading.Thread(
                target=_fire_bg, args=(auto_id, str(item["name"])),
                name=f"wb-auto-fire-{auto_id}", daemon=True,
            ).start()
            dispatched.append({"id": auto_id, "name": str(item["name"]), "dispatched": True})
        try:
            _prune()
        except Exception:
            pass
        return {"now": _local_stamp(), "dispatched": dispatched}
    finally:
        _tick_lock.release()
