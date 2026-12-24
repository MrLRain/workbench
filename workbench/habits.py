"""习惯提炼：从运行 / 聊天记录里离线统计「这个用户平时怎么干活」。

不调用模型：全部是取库 + Python 计数，零费用、可重跑、结果确定。产出三样东西：

- ``habits.md``：给人看的统计全文（记忆页直接渲染它）；
- ``habits.json``：给程序读的同一份数据；
- ``habits.manual.md``：手写补充。统计错了或想加规矩，直接写在这里，原样进提示词。

:func:`prompt_lines` 给后续任务的提示词提供几行精简的习惯。**样本太少的统计不进
提示词**（ thresholds 见下），避免拿两三次巧合当规律；每一行都只是倾向，提示词里
写明了与当前指令冲突时以当前指令为准。

开关：``WORKBENCH_TREE=0`` 连日志带习惯整体关闭；``WORKBENCH_HABITS_INJECT=0`` 只关
注入（页面上的开关也打不开），其余照常记录与提炼。
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from workbench import runner, tree
from workbench.config import settings
from workbench.db import connection, kv_get, kv_set

MIN_RUNS = 5          # 运行次数：模式 / 规模 / 活跃时段类统计的门槛
MIN_ITEMS = 8         # 清单条目：任务类型统计的门槛
MIN_APPROVALS = 5     # 审批次数：审批习惯的门槛
MIN_WRITES = 5        # 落盘次数：常改目录的门槛
MIN_CHAT = 10         # 聊天条数：聊天习惯的门槛
REFRESH_DEBOUNCE = 600.0   # 运行收尾后多久之内不重复提炼（秒）
MAX_LINES = 12        # 进提示词的行数上限
MANUAL_LINES = 8      # 手写区最多带几行进提示词
_KEY_INJECT = "habits.inject"

_MODE_LABEL = {"live": "实际执行", "dry": "只读演练", "test": "测试"}
_KIND_LABEL = {"code": "改代码", "doc": "产出文档", "check": "只读核对"}
_STATUS_LABEL = {"done": "已完成", "failed": "失败", "cancelled": "已停止",
                 "partial": "部分完成", "skipped": "跳过", "pending": "未开始", "running": "执行中"}
_WEEKDAYS = "一二三四五六日"

# 附加指令里常见的「纠偏用语」：用户反复强调什么，就是最该提前记住的习惯
_EXTRA_PHRASES: tuple[tuple[str, str], ...] = (
    ("要求先演练 / 先给方案再动手", r"先演练|先给(个|出)?方案|先别改|不要直接改|先确认|先核对"),
    ("限定范围（别管 / 只改 / 只看）", r"别管|不要管|不用管|不管|只管|只改|只看|只在|仅限|不要动|别碰|不要碰"),
    ("要求跑验证", r"验证|跑一遍|编译|自测|单测|测试通过"),
    ("要求中文简报", r"中文|简报|汇报"),
    ("不许编造 / 拿不准要标注", r"不要编造|不许编造|未确认|不确定|不要猜"),
)
_CHAT_INTENTS: tuple[tuple[str, str], ...] = (
    ("新建任务", r"加个任务|新增任务|新建任务|创建任务|加一条|建个任务|加任务"),
    ("完成 / 更新任务", r"完成\s*\d|标记完成|汇总[:：]|改成|设为|指派|排到|重开"),
    ("查看 / 统计", r"列出|看看|查看|有哪些|今天|本周|待办|计划|统计|汇总|周报"),
    ("导出 / 打印", r"导出|打印"),
    ("代码空间", r"代码空间|索引代码|搜代码|读文件|切到|搜一下"),
    ("数据库", r"查数据库|SELECT|select|\bsql\b"),
)

_LOCK = threading.RLock()         # 提炼互斥：可重入，maybe_refresh 持锁时再进 distill 不会自锁
_LAST_REFRESH = 0.0
_INJECT_CACHE: dict[str, Any] = {"at": 0.0, "value": None}
_DATA_CACHE: dict[str, Any] = {"stamp": None, "data": None}


# ---------------------------------------------------------------------------
# 开关
# ---------------------------------------------------------------------------


def inject_enabled() -> bool:
    """习惯是否进提示词。环境变量是硬闸；页面开关存在 kv 里，进程内缓存 30 秒。"""
    if not (settings.tree_enabled and settings.habits_inject):
        return False
    now = time.monotonic()
    if _INJECT_CACHE["value"] is None or now - _INJECT_CACHE["at"] > 30:
        _INJECT_CACHE["value"] = kv_get(_KEY_INJECT, "1") != "0"
        _INJECT_CACHE["at"] = now
    return bool(_INJECT_CACHE["value"])


def set_inject(enabled: bool) -> dict[str, Any]:
    kv_set(_KEY_INJECT, "1" if enabled else "0")
    _INJECT_CACHE["value"] = bool(enabled)
    _INJECT_CACHE["at"] = time.monotonic()
    out = status()
    return {"inject": out["inject"], "locked": out["locked"]}


# ---------------------------------------------------------------------------
# 取数与统计
# ---------------------------------------------------------------------------


def _json_list(raw: Any) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _dt(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone()


def _avg(values: list[float]) -> float:
    return round(sum(values) / len(values), 1) if values else 0.0


def _top(counter: Counter, limit: int, min_count: int = 1) -> list[list[Any]]:
    return [[k, v] for k, v in counter.most_common(limit * 4) if v >= min_count and k][:limit]


_CJK = re.compile(r"[\u4e00-\u9fff]")


def _words(counter: Counter, limit: int, min_count: int = 1) -> list[list[Any]]:
    """高频词：中文按「最长词」归并——「流转」「日志」都含在「流转日志」里，只留一个。
    英文标识符不归并（LIMS 与 LIMS_GZ 是两个东西）。"""
    picked: list[str] = []
    for word, count in counter.most_common():
        if count < min_count or not word:
            continue
        low = str(word).lower()
        if _CJK.search(low) and any(p in low or low in p for p in picked):
            continue
        picked.append(low)
        if len(picked) >= limit:
            break
    return [[w, c] for w, c in counter.most_common() if str(w).lower() in picked]


def _collect() -> dict[str, Any]:
    """把统计要用的行一次取齐并算完。只取用得上的列——步骤明细、汇总正文都不拉。"""
    conn = connection()
    runs = [dict(r) for r in conn.execute(
        "SELECT id, task_id, mode, status, checklist, created_at, started_at, finished_at,"
        " SUBSTR(error, 1, 120) AS error FROM task_runs ORDER BY id"
    ).fetchall()]

    mode: Counter = Counter()
    status: Counter = Counter()
    kinds: Counter = Counter()
    item_status: Counter = Counter()
    sizes: list[int] = []
    turns_ok: list[int] = []
    turns_bad: list[int] = []
    durations: dict[str, list[int]] = {}
    hours: Counter = Counter()
    weekdays: Counter = Counter()
    errors: Counter = Counter()
    first_live: dict[int, int] = {}
    dry_by_task: dict[int, list[int]] = {}
    run_task_ids: set[int] = set()
    for r in runs:
        rmode, rstatus = str(r.get("mode") or ""), str(r.get("status") or "")
        mode[rmode] += 1
        status[rstatus] += 1
        rid, tid = int(r["id"]), int(r.get("task_id") or 0)
        if tid:
            run_task_ids.add(tid)
        if rmode == "live" and tid:
            first_live.setdefault(tid, rid)
        elif rmode == "dry" and tid:
            dry_by_task.setdefault(tid, []).append(rid)
        if rmode != "test":    # 测试运行的清单是用例，不代表任务类型
            items = [it for it in _json_list(r.get("checklist")) if isinstance(it, dict)]
            sizes.append(len(items))
            for it in items:
                kinds[str(it.get("kind") or "check")] += 1
                istate = str(it.get("status") or "pending")
                item_status[istate] += 1
                turns = int(it.get("turns") or 0)
                if turns and istate == "done":
                    turns_ok.append(turns)
                elif turns and istate in ("partial", "failed"):
                    turns_bad.append(turns)
        started = _dt(r.get("started_at") or r.get("created_at"))
        if started:
            hours[started.hour] += 1
            weekdays[started.weekday()] += 1
        finished = _dt(r.get("finished_at"))
        if started and finished and rstatus in ("done", "failed", "cancelled"):
            durations.setdefault(rmode, []).append(max(0, int((finished - started).total_seconds())))
        if rstatus == "failed" and r.get("error"):
            text = " ".join(str(r["error"]).split())[:70]
            # 服务重启/进程退出属于外部中断，不是模型或代码的失败，不进纠偏统计。
            if not text.startswith("服务重启导致运行中断"):
                errors[text] += 1

    tasks = [dict(r) for r in conn.execute(
        "SELECT id, title, description, tags, priority FROM tasks").fetchall()]
    tags: Counter = Counter()
    words: Counter = Counter()
    for t in tasks:
        if run_task_ids and int(t["id"]) not in run_task_ids:
            continue    # 没派给 Agent 的待办不说明「怎么让 Agent 干活」
        for tag in _json_list(t.get("tags")):
            tags[str(tag)] += 1
        for w in set(runner.keywords_of({"title": t.get("title"), "description": t.get("description")})):
            words[w] += 1

    writes = [dict(r) for r in conn.execute(
        "SELECT op, path FROM code_writes WHERE op IN ('write','patch','delete','move')").fetchall()]
    landing: Counter = Counter()
    exts: Counter = Counter()
    for w in writes:
        rel = str(w.get("path") or "").replace("\\", "/").strip("/")
        parts = [p for p in rel.split("/") if p]
        if not parts:
            continue
        landing["/".join(parts[:2]) if len(parts) > 2 else parts[0]] += 1
        suffix = PurePosixPath(rel).suffix.lower()
        if suffix:
            exts[suffix] += 1

    approved = rejected = 0
    by_tool: dict[str, list[int]] = {}
    for r in conn.execute(
        "SELECT title, tool FROM run_steps WHERE kind='approve' AND title LIKE '审批：%'"
    ).fetchall():
        ok = "已批准" in str(r["title"])
        approved += int(ok)
        rejected += int(not ok)
        bucket = by_tool.setdefault(str(r["tool"] or "?"), [0, 0])
        bucket[0 if ok else 1] += 1
    turn_go = turn_stop = 0
    for r in conn.execute(
        "SELECT title FROM run_steps WHERE kind='approve' AND title LIKE '轮次决定：%'"
    ).fetchall():
        if "继续" in str(r["title"]):
            turn_go += 1
        else:
            turn_stop += 1
    decisions: Counter = Counter(
        str(r["title"]).split("：", 1)[-1].strip()
        for r in conn.execute(
            "SELECT title FROM run_steps WHERE kind='approve' AND title LIKE '方案决策：%'"
        ).fetchall()
    )

    extras: list[str] = []
    resumes = 0
    for r in conn.execute(
        "SELECT detail FROM run_steps WHERE kind='note' AND title='附加指令'"
    ).fetchall():
        text = runner._redact(str(r["detail"] or ""))
        if text.startswith("这是运行"):
            resumes += 1          # 续跑说明是 runner 生成的，不算用户原话；但续跑本身是个习惯信号
        else:
            extras.append(text)
    extra_words: Counter = Counter()
    phrases: Counter = Counter()
    for text in extras:
        for w in set(runner.keywords_of({"title": text})):
            extra_words[w] += 1
        for label, pattern in _EXTRA_PHRASES:
            if re.search(pattern, text):
                phrases[label] += 1

    chat_rows = [dict(r) for r in conn.execute(
        "SELECT SUBSTR(content, 1, 300) AS content, created_at FROM messages "
        "WHERE role='user' AND session_id NOT LIKE 'automation:%' "
        "ORDER BY id DESC LIMIT 500"
    ).fetchall()]
    chat_tools: Counter = Counter()
    chat_intents: Counter = Counter()
    chat_hours: Counter = Counter()
    # 只看最近 300 条回复；动作 JSON 截到 2 万字符，超长的（带整表数据的列表类结果）解析不了就跳过
    for r in conn.execute(
        "SELECT SUBSTR(actions, 1, 20000) AS actions FROM messages "
        "WHERE role='assistant' AND session_id NOT LIKE 'automation:%' "
        "ORDER BY id DESC LIMIT 300"
    ).fetchall():
        for a in _json_list(r["actions"]):
            if isinstance(a, dict) and a.get("tool"):
                chat_tools[str(a["tool"])] += 1
    for r in chat_rows:
        text = str(r.get("content") or "")
        for label, pattern in _CHAT_INTENTS:
            if re.search(pattern, text):
                chat_intents[label] += 1
        at = _dt(r.get("created_at"))
        if at:
            chat_hours[at.hour] += 1

    return {
        "runs": len(runs), "finished": sum(
            int(v) for k, v in status.items() if k in ("done", "failed", "cancelled")),
        "mode": mode, "status": status, "kinds": kinds, "item_status": item_status,
        "sizes": sizes, "turns_ok": turns_ok, "turns_bad": turns_bad, "durations": durations,
        "hours": hours, "weekdays": weekdays, "errors": errors,
        "first_live": first_live, "dry_by_task": dry_by_task,
        "tasks": len(run_task_ids), "tags": tags, "words": words,
        "writes": len(writes), "landing": landing, "exts": exts,
        "approved": approved, "rejected": rejected, "by_tool": by_tool,
        "turn_go": turn_go, "turn_stop": turn_stop, "decisions": decisions,
        "extras": extras, "resumes": resumes, "extra_words": extra_words, "phrases": phrases,
        "chat": len(chat_rows), "chat_tools": chat_tools, "chat_intents": chat_intents,
        "chat_hours": chat_hours,
    }


def _pct(part: int, total: int) -> int:
    return round(part * 100 / total) if total else 0


def _shape(c: dict[str, Any]) -> dict[str, Any]:
    """原始计数 → habits.json 的结构（全是小数字，可以直接读、也方便以后换提炼方式）。"""
    dry_before = {"tasks": 0, "of": len(c["first_live"])}
    for tid, live_id in c["first_live"].items():
        if any(i < live_id for i in c["dry_by_task"].get(tid, [])):
            dry_before["tasks"] += 1
    by_tool = {tool: {"approved": v[0], "rejected": v[1]} for tool, v in c["by_tool"].items()}
    most_rejected = sorted(by_tool.items(), key=lambda kv: -kv[1]["rejected"])
    worst = most_rejected[0] if most_rejected and most_rejected[0][1]["rejected"] else None
    live_tasks = len(c["first_live"])
    durations = {
        _MODE_LABEL.get(k, k): {"n": len(v), "avg_sec": int(_avg(v))}
        for k, v in sorted(c["durations"].items())
    }
    return {
        "sample": {
            "runs": c["runs"], "finished": c["finished"], "items": sum(c["kinds"].values()),
            "tasks": c["tasks"], "writes": c["writes"],
            "approvals": c["approved"] + c["rejected"], "extras": len(c["extras"]),
            "chat": c["chat"],
        },
        "mode": {_MODE_LABEL.get(k, k): v for k, v in c["mode"].most_common()},
        "status": {_STATUS_LABEL.get(k, k): v for k, v in c["status"].most_common()},
        "dry_before_live": {**dry_before, "live_tasks": live_tasks},
        "kinds": {_KIND_LABEL.get(k, k): v for k, v in c["kinds"].most_common()},
        "item_status": {_STATUS_LABEL.get(k, k): v for k, v in c["item_status"].most_common()},
        "checklist": {
            "avg_items": _avg(c["sizes"]),
            "avg_turns_done": _avg(c["turns_ok"]), "avg_turns_undone": _avg(c["turns_bad"]),
        },
        "durations": durations,
        "tags": _top(c["tags"], 8),
        "title_words": _words(c["words"], 12),
        "landing": _top(c["landing"], 8),
        "exts": _top(c["exts"], 6),
        "approval": {
            "approved": c["approved"], "rejected": c["rejected"], "total": c["approved"] + c["rejected"],
            "rate": _pct(c["approved"], c["approved"] + c["rejected"]),
            "by_tool": by_tool, "most_rejected": worst[0] if worst else "",
            "turn_continue": c["turn_go"], "turn_stop": c["turn_stop"],
            "decisions": _top(c["decisions"], 5),
        },
        "extra": {
            "runs": len(c["extras"]), "share": _pct(len(c["extras"]), c["runs"]),
            "phrases": _top(c["phrases"], len(_EXTRA_PHRASES)),
            "words": _words(c["extra_words"], 10, min_count=2),
        },
        "corrections": {
            "resumes": c["resumes"], "resume_share": _pct(c["resumes"], c["runs"]),
            "cancelled": c["status"].get("cancelled", 0),
            "cancel_share": _pct(c["status"].get("cancelled", 0), c["finished"]),
            "errors": _top(c["errors"], 5),
        },
        "hours": [[f"{h:02d}:00", n] for h, n in sorted(c["hours"].items())],
        "weekdays": [[f"周{_WEEKDAYS[d]}", n] for d, n in sorted(c["weekdays"].items())],
        "chat": {
            "tools": _top(c["chat_tools"], 8), "intents": _top(c["chat_intents"], 6),
            "hours": [[f"{h:02d}:00", n] for h, n in sorted(c["chat_hours"].items())],
        },
    }


# ---------------------------------------------------------------------------
# 提示词里的几行
# ---------------------------------------------------------------------------


def _lines(h: dict[str, Any]) -> list[str]:
    """统计 → 最多 MAX_LINES 行。每一类都有自己的样本门槛，不够就不列。"""
    s = h.get("sample") or {}
    runs = int(s.get("finished") or 0)
    out: list[str] = []

    for line in _manual_lines():
        out.append(line)

    mode = h.get("mode") or {}
    if runs >= MIN_RUNS and mode:
        total = sum(mode.values()) or 1
        line = "执行方式：" + "、".join(f"{k} {round(v * 100 / total)}%" for k, v in mode.items())
        dbl = h.get("dry_before_live") or {}
        if dbl.get("of"):
            line += f"；同一任务先演练再执行的 {dbl['tasks']}/{dbl['of']}"
        out.append(line)

    kinds = h.get("kinds") or {}
    n_items = sum(kinds.values())
    if n_items >= MIN_ITEMS:
        out.append("任务类型：" + "、".join(f"{k} {round(v * 100 / n_items)}%" for k, v in kinds.items()))

    size = h.get("checklist") or {}
    if runs >= MIN_RUNS and size.get("avg_items"):
        line = f"清单规模：平均 {size['avg_items']} 条/次"
        if size.get("avg_turns_done"):
            line += f"，做完的一条平均 {size['avg_turns_done']} 轮"
        if size.get("avg_turns_undone"):
            line += f"；没做完的一条平均 {size['avg_turns_undone']} 轮"
        out.append(line)

    appr = h.get("approval") or {}
    if appr.get("total", 0) >= MIN_APPROVALS:
        line = f"审批：批准率 {appr['rate']}%"
        if appr.get("most_rejected"):
            tool = appr["most_rejected"]
            line += f"；{tool} 被拒最多（{appr['by_tool'][tool]['rejected']} 次）"
        if appr.get("turn_continue", 0) + appr.get("turn_stop", 0) >= MIN_APPROVALS:
            line += "；轮次用尽时多选" + ("继续执行" if appr["turn_continue"] >= appr["turn_stop"] else "终结本条")
        out.append(line)

    extra = h.get("extra") or {}
    if extra.get("runs", 0) >= MIN_RUNS:
        bits = [f"{extra['share']}% 的运行写了附加指令"]
        bits += [f"{label.split('（')[0]} {n} 次" for label, n in (extra.get("phrases") or [])[:3]]
        out.append("附加指令：" + "；".join(bits))

    landing = h.get("landing") or []
    if int(s.get("writes") or 0) >= MIN_WRITES and landing:
        out.append("常改目录：" + "、".join(f"{d}（{n}）" for d, n in landing[:4]))

    hours = h.get("hours") or []
    if runs >= MIN_RUNS and len(hours) >= 2:
        peak = sorted(hours, key=lambda hn: -hn[1])[:3]
        out.append("活跃时段：" + "、".join(f"{h} 前后 {n} 次" for h, n in sorted(peak)))

    chat = h.get("chat") or {}
    if int(s.get("chat") or 0) >= MIN_CHAT and (chat.get("intents") or chat.get("tools")):
        out.append("聊天常用：" + "、".join(f"{k} {n} 次" for k, n in (chat.get("intents") or [])[:3]))
    return [_clip_line(line) for line in out[:MAX_LINES]]


def _clip_line(line: str, limit: int = 140) -> str:
    return line if len(line) <= limit else line[:limit - 1] + "…"


def _load() -> dict[str, Any]:
    """读 habits.json，按文件 mtime / 大小缓存——提示词拼装每轮都会来问。"""
    path = settings.tree_dir / "habits.json"
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        if _DATA_CACHE["stamp"] == stamp and _DATA_CACHE["data"] is not None:
            return _DATA_CACHE["data"]
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
    except (OSError, ValueError):
        return {}
    _DATA_CACHE.update(stamp=stamp, data=data)
    return data

def prompt_lines() -> list[str]:
    return _lines(_load())


def prompt_block() -> str:
    """提示词里的「用户习惯」小节；注入关着或还没有足够样本时是空串。"""
    if not inject_enabled():
        return ""
    lines = prompt_lines()
    if not lines:
        return ""
    head = "## 用户习惯（从历史运行离线统计；样本不足的不列，只是倾向，与当前指令冲突时以当前指令为准）\n"
    return "\n" + head + "".join(f"- {line}\n" for line in lines)


# ---------------------------------------------------------------------------
# 手写区
# ---------------------------------------------------------------------------


def manual_path() -> Path:
    return settings.tree_dir / "habits.manual.md"


_MANUAL_TEMPLATE = """# 手写补充的习惯

统计漏掉的、或你想明确要求的工作方式，一条一行写在这里（`- ` 开头），
会原样放进 Agent 的提示词（最多带 {lines} 行，每行 {width} 字以内）。
统计部分在 habits.md，改不了；要纠正它，在这里写一条相反的就行。

> 写法示例（这两行是引用，不会被当成习惯；去掉开头的 `> ` 才算数）：
> - 先只读演练给我看落点，我确认后再实际执行
> - 改完必须跑一遍验证，验证不过不算完成
"""


def manual_text() -> str:
    try:
        return manual_path().read_text(encoding="utf-8")
    except OSError:
        return ""


def _manual_lines() -> list[str]:
    """手写区里算「习惯」的行：以 - 开头的条目，标题和说明不进提示词。"""
    lines: list[str] = []
    for raw in manual_text().splitlines():
        text = raw.strip()
        if text.startswith(("- ", "* ")):
            text = text[2:].strip()
            if text:
                lines.append(_clip_line(text, 120))
        if len(lines) >= MANUAL_LINES:
            break
    return lines


def set_manual(content: str) -> dict[str, Any]:
    """页面保存手写区：第一次保存时在正文前补上模板说明，之后整体覆盖。"""
    text = (content or "").replace("\r\n", "\n").strip("\n")
    path = manual_path()
    with tree._LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() and text:
            text = _MANUAL_TEMPLATE.format(lines=MANUAL_LINES, width=120) + "\n" + text.lstrip("\n")
        tree._write(path, text + "\n")
    out = status()
    return {"ok": True, "manual": out["manual"], "lines": out["lines"]}


# ---------------------------------------------------------------------------
# 提炼
# ---------------------------------------------------------------------------


def _render_md(h: dict[str, Any]) -> str:
    s = h.get("sample") or {}
    runs = int(s.get("finished") or 0)
    L = [
        "# 用户习惯（自动提炼）", "",
        f"提炼时间：{h.get('distilled_at', '')}　样本：运行 {s.get('runs', 0)}（已结束 {runs}）"
        f" · 清单 {s.get('items', 0)} 条 · 落盘 {s.get('writes', 0)} 次 · 审批 {s.get('approvals', 0)} 次"
        f" · 附加指令 {s.get('extras', 0)} 次 · 聊天 {s.get('chat', 0)} 条", "",
        "> 纯离线统计，不调用模型。标「样本不足」的条目不进提示词。",
        "> 统计不准或想补充：写进 `habits.manual.md`，那里的条目原样进提示词。", "",
    ]

    def need(ok: bool) -> str:
        return "" if ok else "　_样本不足，不进提示词_"

    def rows(pairs: list[Any], unit: str = "次", limit: int = 8) -> list[str]:
        return [f"- {name}：{count} {unit}" for name, count in pairs[:limit]] or ["- （暂无）"]

    mode = h.get("mode") or {}
    L += ["## 执行方式" + need(runs >= MIN_RUNS), ""]
    L += rows(list(mode.items()))
    dbl = h.get("dry_before_live") or {}
    if dbl.get("of"):
        L.append(f"- 同一任务先演练再执行的：{dbl['tasks']}/{dbl['of']}")
    L += [f"- 结果：" + "、".join(f"{k} {v}" for k, v in (h.get("status") or {}).items())] if h.get("status") else []
    for name, d in (h.get("durations") or {}).items():
        L.append(f"- {name}耗时：平均 {_fmt_dur(d['avg_sec'])}（{d['n']} 次）")

    kinds = h.get("kinds") or {}
    L += ["", "## 任务类型" + need(sum(kinds.values()) >= MIN_ITEMS), ""]
    total_items = sum(kinds.values()) or 1
    L += [f"- {k}：{v} 条（{_pct(v, total_items)}%）" for k, v in kinds.items()] or ["- （暂无）"]
    if h.get("tags"):
        L.append("- 标签：" + "、".join(f"{t} {n}" for t, n in h["tags"]))
    if h.get("title_words"):
        L.append("- 高频词：" + "、".join(w for w, _ in h["title_words"]))

    size = h.get("checklist") or {}
    L += ["", "## 清单与轮次" + need(runs >= MIN_RUNS), ""]
    L.append(f"- 平均每次 {size.get('avg_items', 0)} 条清单")
    if size.get("avg_turns_done"):
        L.append(f"- 做完的一条平均 {size['avg_turns_done']} 轮")
    if size.get("avg_turns_undone"):
        L.append(f"- 没做完的一条平均 {size['avg_turns_undone']} 轮")
    L.append("- 条目结果：" + "、".join(f"{k} {v}" for k, v in (h.get("item_status") or {}).items()))

    appr = h.get("approval") or {}
    L += ["", "## 审批习惯" + need(int(appr.get("total") or 0) >= MIN_APPROVALS), ""]
    L.append(f"- 批准 {appr.get('approved', 0)} 次 · 拒绝 {appr.get('rejected', 0)} 次 · 批准率 {appr.get('rate', 0)}%")
    for tool, d in sorted((appr.get("by_tool") or {}).items(), key=lambda kv: -kv[1]["rejected"]):
        L.append(f"- {tool}：批准 {d['approved']} · 拒绝 {d['rejected']}")
    if appr.get("turn_continue", 0) or appr.get("turn_stop", 0):
        L.append(f"- 轮次用尽时：继续执行 {appr['turn_continue']} 次 · 终结本条 {appr['turn_stop']} 次")
    if appr.get("decisions"):
        L.append("- 方案决策：" + "、".join(f"{k} {n} 次" for k, n in appr["decisions"]))

    extra = h.get("extra") or {}
    L += ["", "## 附加指令（派发时你额外写的话）" + need(int(extra.get("runs") or 0) >= MIN_RUNS), ""]
    L.append(f"- {extra.get('runs', 0)} 次运行带了附加指令（占 {extra.get('share', 0)}%）")
    L += [f"- {label}：{n} 次" for label, n in (extra.get("phrases") or [])]
    if extra.get("words"):
        L.append("- 高频词：" + "、".join(f"{w} {n}" for w, n in extra["words"]))

    cor = h.get("corrections") or {}
    L += ["", "## 纠偏与失败" + need(runs >= MIN_RUNS), ""]
    L.append(f"- 续跑 {cor.get('resumes', 0)} 次（占 {cor.get('resume_share', 0)}%）"
             f" · 人工停止 {cor.get('cancelled', 0)} 次（占 {cor.get('cancel_share', 0)}%）")
    L += [f"- 失败原因：{text}（{n} 次）" for text, n in (cor.get("errors") or [])[:5]]

    landing = h.get("landing") or []
    L += ["", "## 常改的目录" + need(int(s.get("writes") or 0) >= MIN_WRITES), ""]
    L += rows(landing) if landing else ["- （暂无落盘改动）"]
    if h.get("exts"):
        L.append("- 文件类型：" + "、".join(f"{e} {n}" for e, n in h["exts"]))

    L += ["", "## 活跃时段" + need(runs >= MIN_RUNS), ""]
    L.append("- 按小时：" + ("、".join(f"{h_} {n}" for h_, n in (h.get("hours") or [])) or "（暂无）"))
    L.append("- 按星期：" + ("、".join(f"{d} {n}" for d, n in (h.get("weekdays") or [])) or "（暂无）"))

    chat = h.get("chat") or {}
    L += ["", "## 聊天框" + need(int(s.get("chat") or 0) >= MIN_CHAT), ""]
    L.append("- 常用意图：" + ("、".join(f"{k} {n} 次" for k, n in (chat.get("intents") or [])) or "（暂无）"))
    L.append("- 常用工具：" + ("、".join(f"{k} {n} 次" for k, n in (chat.get("tools") or [])) or "（暂无）"))
    L.append("- 按小时：" + ("、".join(f"{h_} {n}" for h_, n in (chat.get("hours") or [])) or "（暂无）"))

    manual = _manual_lines()
    L += ["", "## 手写补充", ""]
    L += [f"- {line}" for line in manual] or ["- （还没写。编辑 `habits.manual.md`，或在记忆页的文本框里加）"]

    L += ["", "## 进提示词的行", ""]
    for line in _lines(h):
        L.append(f"- {line}")
    if len(_lines(h)) <= len(manual):
        L.append("- （样本还不够：每类统计各有门槛，跑几次任务后自动出现）")
    return "\n".join(L) + "\n"


def _fmt_dur(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes} 分 {sec:02d} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def distill() -> dict[str, Any]:
    """重新统计并写 habits.md / habits.json；返回给页面的一份摘要。"""
    if not tree.enabled():
        raise RuntimeError("工作树日志已关闭（WORKBENCH_TREE=0），习惯提炼一并关闭")
    with _LOCK:
        h = _shape(_collect())
        h["distilled_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        data = json.dumps(h, ensure_ascii=False, indent=2)
        _DATA_CACHE.update(stamp=None, data=None)
        root = settings.tree_dir
        with tree._LOCK:
            root.mkdir(parents=True, exist_ok=True)
            manual = manual_path()
            if not manual.exists():
                tree._write(manual, _MANUAL_TEMPLATE.format(lines=MANUAL_LINES, width=120))
            tree._write(root / "habits.json", data)
            tree._write(root / "habits.md", _render_md(h))
        written = root / "habits.json"
        _DATA_CACHE.update(stamp=(written.stat().st_mtime_ns, written.stat().st_size), data=h)
        return {"sample": h["sample"], "lines": _lines(h), "distilled_at": h["distilled_at"]}


def maybe_refresh(force: bool = False) -> bool:
    """运行收尾后调用：10 分钟内只提炼一次；正在提炼就直接跳过，不排队。"""
    global _LAST_REFRESH
    if not tree.enabled():
        return False
    if not force and time.monotonic() - _LAST_REFRESH < REFRESH_DEBOUNCE:
        return False
    if not _LOCK.acquire(blocking=False):
        return False
    try:
        distill()
        _LAST_REFRESH = time.monotonic()
        return True
    except Exception as exc:   # 观测数据而已，失败不能影响运行
        print(f"[workbench] 习惯提炼跳过：{type(exc).__name__}: {exc}", flush=True)
        return False
    finally:
        _LOCK.release()


def status() -> dict[str, Any]:
    """记忆页用的现状：开关、手写区、样本量、进提示词的行。"""
    data = _load()
    try:
        with (settings.tree_dir / "habits.md").open("r", encoding="utf-8") as fh:
            markdown = fh.read()
    except OSError:
        markdown = ""
    return {
        "inject": inject_enabled(),
        "locked": not (settings.tree_enabled and settings.habits_inject),
        "manual": manual_text(),
        "distilled_at": str(data.get("distilled_at") or ""),
        "sample": data.get("sample") or {},
        "lines": _lines(data) if data else [],
        "md": markdown,
    }
