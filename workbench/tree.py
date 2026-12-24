"""工作树日志：每次询问 → 一棵可读的树，落成 ``tree.md``。

记忆要落得了地，先得有「每次做了什么」的原始记录。这里不调用模型、不猜习惯，
只把库里已有的东西（``task_runs`` / ``run_steps`` / ``code_writes`` /
``run_artifacts`` / ``messages``）按「请求 → 规划 → 清单逐条 → 改动 / 产出 →
验证汇总」拼成一页 Markdown，人能直接翻，库换了记录也还在。习惯提炼在
:mod:`workbench.habits`，它直接对库做统计，不解析这些文件。

目录（``WORKBENCH_TREE_DIR``，默认 ``data/tree/``）::

    tree/
    ├── INDEX.md                          最近条目的索引
    ├── habits.md / habits.json           habits.py 提炼出的习惯
    ├── habits.manual.md                  手写补充，原样进提示词
    ├── runs/<日期>/run-<id>-<启动时间>/tree.md    执行台：一次运行一棵树
    └── chat/<日期>/tree.md                          聊天框：当天的指令按时间追加

运行目录带启动时间，是因为运行编号只在单个库里唯一——SQLite 与 MySQL 来回切时，
同一个编号不会被另一个库的同名运行覆盖。``WORKBENCH_TREE=0`` 整体关闭。
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from workbench import repo, runner
from workbench.config import settings
from workbench.db import connection

MAX_ITEM_STEPS = 30        # 清单每条最多列多少步，多的折叠成一行
MAX_PREP_STEPS = 15
INDEX_ENTRIES = 60         # 索引里带标题列出的条数上限：每写一棵树都要重读这些文件头

_ITEM_LABEL = {
    "pending": "未开始", "running": "执行中", "done": "已完成",
    "partial": "部分完成", "failed": "失败", "skipped": "跳过",
}
_KIND_LABEL = {"code": "改代码", "doc": "产出文档", "check": "只读核对"}
_OP_LABEL = {"write": "写入", "patch": "改动", "delete": "删除", "move": "移动", "mkdir": "建目录"}
_STEP_ICON = {
    "phase": "◈", "tool": "→", "ok": "✓", "err": "✗", "warn": "!", "file": "▤",
    "plan": "▦", "note": "·", "done": "★", "approve": "🔒", "item": "☰",
}
_FINISHED = ("done", "failed", "cancelled")
_HEAD_RE = re.compile(r"^#\s*运行\s*#(\d+)\s*[·:：]\s*(.*)$")
_META_RE = re.compile(r"模式：(.+?)　状态：(.+?)　进度")
_RUN_DIR_RE = re.compile(r"^run-(\d+)-(\d{8}-\d{6})$")
_CHAT_HEAD_RE = re.compile(r"^## \d\d:\d\d:\d\d", re.M)

_LOCK = threading.Lock()   # 写文件 + 重建索引串行化：接口线程与运行线程会同时写


class TreeError(ValueError):
    pass


def enabled() -> bool:
    """工作树是否写盘：环境变量硬闸 + 能力中心「工作树记录」开关。"""
    if not settings.tree_enabled:
        return False
    try:
        from workbench import capabilities

        return capabilities.enabled("worktree")
    except Exception:
        return True


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _dt(value: Any) -> datetime | None:
    """库里的时间戳转成本地时间。运行记录带时区偏移，messages 存的是 UTC，都归一化。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone() if parsed.tzinfo else parsed.astimezone()


def _one(text: Any) -> str:
    return " ".join(str(text or "").split())


def _clip(text: Any, limit: int) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（省略 {len(text) - limit} 字）"


def _dur(start: datetime, end: datetime) -> str:
    seconds = max(0, int((end - start).total_seconds()))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {seconds:02d} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def _step_line(step: dict[str, Any]) -> str:
    kind = str(step.get("kind") or "note")
    tool = str(step.get("tool") or "")
    title = _one(step.get("title"))
    line = f"{_STEP_ICON.get(kind, '·')} {title}"
    if tool and tool not in title:
        line += f"（{tool}）"
    if step.get("ok") is not None and not int(step.get("ok") or 0):
        line += " ✗"
    return line


def _rel(path: Path) -> str:
    return path.relative_to(settings.tree_dir).as_posix()


# ---------------------------------------------------------------------------
# 运行 → 工作树
# ---------------------------------------------------------------------------


def _load_run(run_id: int) -> dict[str, Any]:
    """一次运行拼树要的全部行；只取用得上的列（步骤明细、文件快照不拉）。"""
    run_id = int(run_id)
    conn = connection()
    row = conn.execute("SELECT * FROM task_runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise TreeError(f"运行 {run_id} 不存在")
    run = runner._decode_run(dict(row))
    steps = [dict(r) for r in conn.execute(
        "SELECT seq, kind, phase, title, tool, ok, ms, item, ts FROM run_steps "
        "WHERE run_id=? ORDER BY seq", (run_id,),
    ).fetchall()]
    extra = conn.execute(
        "SELECT detail FROM run_steps WHERE run_id=? AND kind='note' AND title='附加指令' "
        "ORDER BY seq LIMIT 1", (run_id,),
    ).fetchone()
    writes = [dict(r) for r in conn.execute(
        "SELECT op, path FROM code_writes WHERE run_id=? "
        "AND op IN ('write','patch','delete','move') ORDER BY id", (run_id,),
    ).fetchall()]
    arts = [dict(r) for r in conn.execute(
        "SELECT kind, op, path, title, SUBSTR(detail, 1, 300) AS detail FROM run_artifacts "
        "WHERE run_id=? ORDER BY id", (run_id,),
    ).fetchall()]
    task = None
    if run.get("task_id"):
        try:
            task = repo.get_task(int(run["task_id"]))
        except KeyError:
            task = None
    return {"run": run, "steps": steps, "extra": dict(extra) if extra else None,
            "writes": writes, "arts": arts, "task": task}


def _render_run(run: dict[str, Any], steps: list[dict[str, Any]], extra: dict[str, Any] | None,
                task: dict[str, Any] | None, writes: list[dict[str, Any]],
                arts: list[dict[str, Any]]) -> str:
    items = run.get("checklist") or []
    plan = run.get("plan") or []
    status = str(run.get("status") or "")
    started = _dt(run.get("started_at") or run.get("created_at"))
    finished = _dt(run.get("finished_at"))
    # 思考步骤没带正文、「清单 N/M」标记只是把条目原文再念一遍，列出来都是噪声
    live_steps = [s for s in steps if s.get("kind") not in ("think", "item")]

    L: list[str] = [f"# 运行 #{run['id']} · {_one(run.get('title'))}", ""]
    when = "—"
    if started:
        when = started.strftime("%Y-%m-%d %H:%M:%S")
        if finished:
            when += f" → {finished:%H:%M:%S}（{_dur(started, finished)}）"
        elif status in ("queued", "running"):
            when += " → 进行中"
    L.append(f"- 时间：{when}")
    L.append(
        f"- 模式：{run.get('mode_label', '')}　状态：{run.get('status_label', status)}　"
        f"进度：{int(run.get('progress') or 0)}%"
    )
    owner = []
    if task is not None:
        owner.append(f"任务 #{task.get('id')}")
        tags = [str(t) for t in (task.get("tags") or []) if t]
        if tags:
            owner.append("标签 " + "、".join(tags[:6]))
    elif run.get("task_id"):
        owner.append(f"任务 #{run.get('task_id')}")
    if run.get("model"):
        owner.append(f"模型 {run['model']}")
    L.append(f"- 归属：{'　'.join(owner) or '—'}")
    L.append(
        f"- 规模：清单 {len(items)} 条　步骤 {len(live_steps)} 条　"
        f"工具调用 {int(run.get('tool_calls') or 0)}　改动文件 {int(run.get('write_count') or 0)}"
    )
    usage = run.get("usage") or {}
    if usage:
        tot_in = sum(int((b or {}).get("input") or 0) for b in usage.values())
        tot_out = sum(int((b or {}).get("output") or 0) for b in usage.values())
        tot_turns = sum(int((b or {}).get("turns") or 0) for b in usage.values())
        L.append(f"- 用量：输入 {tot_in} / 输出 {tot_out} tokens（{tot_turns} 回合）")

    # 请求：任务原文 + 派发时写的附加指令（续跑 / 测试时是 runner 生成的说明）
    L += ["", "## 请求", ""]
    if task is not None:
        L.append(f"- 任务：{_one(task.get('title'))}")
        if task.get("description"):
            L.append(f"- 描述：{_clip(_one(task.get('description')), 600)}")
    extra_text = _one(runner._redact(str((extra or {}).get("detail") or "")))
    if extra_text:
        is_resume = extra_text.startswith("这是运行")
        L.append(f"- {'续跑说明' if is_resume else '附加指令'}："
                 f"{_clip(extra_text, 300 if is_resume else 600)}")
    if task is None and not extra_text:
        L.append("- （没有留下请求原文）")

    L += ["", f"## 规划（{len(plan)} 条）", ""]
    L += [f"{i + 1}. {_one(s)}" for i, s in enumerate(plan)] or ["（无计划：运行在规划定稿前结束）"]

    by_item: dict[int, list[dict[str, Any]]] = {}
    prep: list[dict[str, Any]] = []
    tail: list[dict[str, Any]] = []
    for s in live_steps:
        idx = int(s.get("item") or 0)
        if idx > 0:
            by_item.setdefault(idx, []).append(s)
        elif s.get("phase") in ("verify", "report"):
            tail.append(s)
        else:
            prep.append(s)

    tally = Counter(str(it.get("status") or "pending") for it in items)
    L += [
        "",
        f"## 清单（{len(items)} 条 · " + " · ".join(
            f"{_ITEM_LABEL.get(k, k)} {v}" for k, v in tally.most_common()
        ) + "）",
        "",
    ]
    if not items and plan:
        # 只读演练只出计划、不落清单状态：把计划按未勾选的条目列出，树才不会缺了主干
        L.append("（只读演练：只给计划，不执行。下面是按计划列出的待办）")
        for i, s in enumerate(plan, 1):
            L.append(f"- [ ] {i}. {_one(s)}　未执行")
    elif not items:
        L.append("（没有清单：运行停在准备阶段，或这次运行不按清单执行）")
    for idx, it in enumerate(items, 1):
        state = str(it.get("status") or "pending")
        own = by_item.get(idx, [])
        meta = [_ITEM_LABEL.get(state, state)]
        if it.get("kind") in _KIND_LABEL:
            meta.append(_KIND_LABEL[it["kind"]])
        if it.get("turns"):
            meta.append(f"{int(it['turns'])} 轮")
        meta.append(f"{len(own)} 步")
        L.append(f"- [{'x' if state == 'done' else ' '}] {idx}. {_one(it.get('text'))}　" + " · ".join(meta))
        changed = [str(p) for p in (it.get("writes") or []) if p]
        if changed:
            L.append("  - 改动：" + "、".join(changed[:8]) + ("…" if len(changed) > 8 else ""))
        if state in ("partial", "failed") and it.get("kind") == "code" and not changed:
            L.append("  - 未落盘：这条瞄准代码，但结束时没有产生文件写入")
        if own:
            L.append("  - 步骤：")
            L += [f"    - {_step_line(s)}" for s in own[:MAX_ITEM_STEPS]]
            if len(own) > MAX_ITEM_STEPS:
                L.append(f"    - …另有 {len(own) - MAX_ITEM_STEPS} 步略")

    if prep:
        L += ["", "## 准备（接收 / 检索 / 计划）", ""]
        L += [f"- {_step_line(s)}" for s in prep[:MAX_PREP_STEPS]]
        if len(prep) > MAX_PREP_STEPS:
            L.append(f"- …另有 {len(prep) - MAX_PREP_STEPS} 步略")

    L += ["", "## 改动与产出", ""]
    if writes:
        seen: set[tuple[str, str]] = set()
        for w in writes:
            key = (str(w.get("op")), str(w.get("path")))
            if key in seen:
                continue
            seen.add(key)
            L.append(f"- {_OP_LABEL.get(key[0], key[0])}：{key[1]}")
    else:
        L.append("- 没有落盘改动")
    docs_out = [a for a in arts if a.get("kind") == "doc_out" and a.get("path")]
    L += [f"- 产出文档：{a['path']}" for a in docs_out[:20]]
    n_code = sum(1 for a in arts if a.get("kind") == "ref_code")
    n_doc = sum(1 for a in arts if a.get("kind") == "ref_doc")
    if n_code or n_doc:
        L.append(f"- 参考依据：代码 {n_code} 处 · 文档 {n_doc} 处")

    L += ["", "## 验证与汇总", ""]
    verifies = [a for a in arts if a.get("kind") == "verify"]
    for a in verifies[:20]:
        line = f"- 验证：{_one(a.get('title'))}"
        if a.get("detail"):
            line += f" — {_clip(_one(a.get('detail')), 200)}"
        L.append(line)
    if tail:
        L += [f"- {_step_line(s)}" for s in tail[:MAX_PREP_STEPS]]
        if len(tail) > MAX_PREP_STEPS:
            L.append(f"- …另有 {len(tail) - MAX_PREP_STEPS} 步略")
    if not verifies and not tail:
        L.append("- （没有验证记录）")

    if run.get("error"):
        L += ["", "## 错误", "", "```", *_clip(runner._redact(str(run["error"])), 1200).splitlines(), "```"]
    if run.get("summary"):
        L += ["", "## 汇总", "", *_clip(runner._redact(str(run["summary"])), 2500).splitlines()]
    return "\n".join(L) + "\n"


def run_tree(run_id: int) -> str:
    """这次运行的工作树原文（不落盘）。"""
    data = _load_run(run_id)
    return _render_run(data["run"], data["steps"], data["extra"], data["task"],
                       data["writes"], data["arts"])


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------


def _run_rel(run: dict[str, Any]) -> str:
    """运行 → 相对路径。目录名带启动时间：编号只在单个库里唯一，切库不互相覆盖。"""
    created = _dt(run.get("created_at")) or _dt(run.get("started_at")) or datetime.now().astimezone()
    return f"runs/{created:%Y-%m-%d}/run-{int(run['id'])}-{created:%Y%m%d-%H%M%S}/tree.md"


def _find_run_file(run: dict[str, Any]) -> Path | None:
    exact = settings.tree_dir / _run_rel(run)
    if exact.is_file():
        return exact
    try:
        day = (_dt(run.get("created_at")) or datetime.now().astimezone()).strftime("%Y-%m-%d")
    except Exception:
        return None
    hits = sorted((settings.tree_dir / "runs" / day).glob(f"run-{int(run['id'])}-*/tree.md"))
    return hits[-1] if hits else None


def _write(path: Path, text: str) -> None:
    """先写临时文件再替换：读到一半的人不会看到半棵树。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)


def _write_run(data: dict[str, Any]) -> dict[str, Any]:
    run = data["run"]
    text = _render_run(run, data["steps"], data["extra"], data["task"], data["writes"], data["arts"])
    path = settings.tree_dir / _run_rel(run)
    with _LOCK:
        _write(path, text)
        _rebuild_index()
    return {"ok": True, "path": _rel(path), "bytes": len(text.encode("utf-8")), "content": text}


def write_run_tree(run_id: int) -> dict[str, Any]:
    """运行收尾后调用：把这棵树落成 tree.md。关闭时是空操作。"""
    if not enabled():
        return {"ok": False, "why": "disabled", "path": ""}
    out = _write_run(_load_run(run_id))
    out.pop("content", None)
    return out


def ensure_run_tree(run_id: int) -> dict[str, Any]:
    """页面点「tree.md」时用：已结束且落过盘就给原文，否则（还在跑）现拼一份。"""
    if not enabled():
        raise TreeError("工作树日志已关闭（.env 里 WORKBENCH_TREE=0）")
    run_id = int(run_id)
    data = _load_run(run_id)
    run = data["run"]
    existing = _find_run_file(run)
    if existing and run.get("status") in _FINISHED:
        try:
            return {"run_id": run_id, "path": _rel(existing),
                    "content": existing.read_text(encoding="utf-8")}
        except OSError:
            pass
    out = _write_run(data)
    out["run_id"] = run_id
    return out


def append_chat(message: str, reply: str, actions: list[Any] | None = None,
                mode: str = "") -> dict[str, Any]:
    """聊天框的一条指令追加到当天的树（``chat/<日期>/tree.md``）。"""
    if not enabled():
        return {"ok": False, "why": "disabled", "path": ""}
    now = datetime.now().astimezone()
    path = settings.tree_dir / "chat" / f"{now:%Y-%m-%d}" / "tree.md"
    lines = [f"## {now:%H:%M:%S} · {mode or 'rules'}"]
    lines.append(f"- 问：{_clip(_one(runner._redact(message)), 2000)}")
    tools: list[str] = []
    for a in actions or []:
        if isinstance(a, dict) and a.get("tool"):
            tools.append(str(a["tool"]) + ("" if a.get("ok", True) else "（失败）"))
    if tools:
        lines.append("- 动作：" + " · ".join(tools[:12]))
    lines.append(f"- 答：{_clip(_one(runner._redact(reply)), 1200)}")
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists()
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            if fresh:
                fh.write(f"# 聊天工作树 · {now:%Y-%m-%d}\n\n每天一页：聊天框里的每条指令按时间追加。\n\n")
            fh.write("\n".join(lines) + "\n\n")
        _rebuild_index()
    return {"ok": True, "path": _rel(path)}


# ---------------------------------------------------------------------------
# 列表 / 读取 / 索引
# ---------------------------------------------------------------------------


def _files() -> tuple[list[Path], list[Path]]:
    root = settings.tree_dir
    if not root.is_dir():
        return [], []
    runs = [p for p in root.glob("runs/*/*/tree.md") if p.is_file()]
    chats = [p for p in root.glob("chat/*/tree.md") if p.is_file()]
    return runs, chats


def _stamp_of(path: Path, kind: str) -> str:
    """条目的「发生时间」：运行取目录名里的启动时间，聊天取文件修改时间。

    不用文件 mtime 给运行排序——补历史时几十棵树同一分钟落盘，时间全一样。
    """
    if kind == "run":
        hit = _RUN_DIR_RE.match(path.parent.name)
        if hit:
            s = hit.group(2)
            return f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[9:11]}:{s[11:13]}:{s[13:15]}"
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        return ""


def _entry(path: Path, kind: str, at: str = "") -> dict[str, Any]:
    stat = path.stat()
    rel = _rel(path)
    try:
        with path.open("r", encoding="utf-8") as fh:
            # 运行树只要文件头（标题 + 状态行）；聊天树要数当天有几条指令，整篇读
            head = fh.read(500_000 if kind == "chat" else 4000)
    except OSError:
        head = ""
    entry: dict[str, Any] = {
        "kind": kind, "run_id": 0, "day": path.parent.parent.name, "path": rel,
        "at": at or _stamp_of(path, kind),
        "mtime": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "size": stat.st_size, "title": "", "status": "", "status_label": "", "mode_label": "",
    }
    if kind == "chat":
        entry["title"] = f"聊天工作树 · {entry['day']}"
        entry["status"] = "chat"
        entry["status_label"] = f"{len(_CHAT_HEAD_RE.findall(head))} 条指令"
        return entry
    first = (head.split("\n", 1) or [""])[0]
    hit = _HEAD_RE.match(first.strip())
    if hit:
        entry["run_id"] = int(hit.group(1))
        entry["title"] = hit.group(2).strip()
    meta = _META_RE.search(head)
    if meta:
        entry["mode_label"] = meta.group(1)
        entry["status_label"] = meta.group(2)
        entry["status"] = {
            "已完成": "done", "失败": "failed", "已停止": "cancelled",
            "进行中": "running", "排队中": "queued",
        }.get(meta.group(2), "")
    return entry


def list_entries(limit: int = 60) -> list[dict[str, Any]]:
    """最近的工作树，按发生时间倒序。先按路径定序，只给排进前 limit 的读文件头。"""
    runs, chats = _files()
    dated = sorted(
        ((_stamp_of(p, k), p, k) for p, k in [(p, "run") for p in runs] + [(p, "chat") for p in chats]),
        key=lambda t: t[0], reverse=True,
    )
    out: list[dict[str, Any]] = []
    for at, path, kind in dated[: max(1, int(limit))]:
        try:
            out.append(_entry(path, kind, at))
        except OSError:
            continue
    return out


def count_entries() -> dict[str, int]:
    runs, chats = _files()
    return {"runs": len(runs), "chat": len(chats)}


def read_entry(path: str) -> dict[str, Any]:
    """读一篇 tree.md。只认 tree 目录里的 .md，越界的路径直接拒。"""
    root = settings.tree_dir.resolve()
    target = (root / str(path or "").replace("\\", "/")).resolve()
    if not target.is_relative_to(root) or target.suffix.lower() != ".md":
        raise TreeError("只能读取工作树目录里的 Markdown 文件")
    if not target.is_file():
        raise TreeError(f"没有这篇工作树：{path}")
    return {"path": target.relative_to(root).as_posix(),
            "content": target.read_text(encoding="utf-8"), "size": target.stat().st_size}


def _rebuild_index() -> None:
    runs, chats = count_entries().values()
    entries = list_entries(INDEX_ENTRIES)
    L = [
        "# 工作树索引", "",
        f"最近更新：{datetime.now():%Y-%m-%d %H:%M:%S}　共 {runs} 次运行 · {chats} 个聊天日",
        "",
        "- `runs/<日期>/run-<编号>-<启动时间>/tree.md`：执行台一次运行一棵树",
        "- `chat/<日期>/tree.md`：聊天框当天的指令",
        "- `habits.md`：从这些记录里离线提炼的习惯；`habits.manual.md` 是手写补充",
        "",
    ]
    by_day: dict[str, list[dict[str, Any]]] = {}
    for e in entries:
        by_day.setdefault(e["day"], []).append(e)
    for day in sorted(by_day, reverse=True):
        L += [f"## {day}", ""]
        for e in by_day[day]:
            if e["kind"] == "chat":
                label = f"聊天 · {e['status_label']}"
            else:
                label = (f"运行 #{e['run_id'] or '?'} · {e['title'] or '（无标题）'} · "
                         f"{e['status_label'] or e['status']}")
            if len(label) > 72:
                label = label[:71] + "…"
            L.append(f"- [{label}]({e['path']})　{e['at'][11:16]}")
        L.append("")
    _write(settings.tree_dir / "INDEX.md", "\n".join(L) + "\n")


def backfill(limit: int = 300) -> dict[str, Any]:
    """给历史运行补 tree.md（服务启动时跑一次）：只补已结束、还没落过盘的。"""
    if not enabled():
        return {"written": 0, "scanned": 0, "skipped": 0}
    rows = connection().execute(
        "SELECT id, created_at FROM task_runs WHERE status IN ('done','failed','cancelled') "
        "ORDER BY id DESC LIMIT ?", (int(limit),),
    ).fetchall()
    written = skipped = 0
    for row in rows:
        try:
            if row["created_at"] and (settings.tree_dir / _run_rel(dict(row))).is_file():
                skipped += 1
                continue
            data = _load_run(int(row["id"]))
            if _find_run_file(data["run"]) is not None:
                skipped += 1
                continue
            _write_run(data)
            written += 1
        except Exception as exc:  # 一条补不上不该挡住后面的
            print(f"[workbench] 运行 #{row['id']} 的工作树补齐跳过：{exc}", flush=True)
    with _LOCK:
        _rebuild_index()
    return {"written": written, "scanned": len(rows), "skipped": skipped}


def overview() -> dict[str, Any]:
    """记忆页一次拿齐：开关、目录、条数、最近的工作树、习惯现状。"""
    from workbench import habits

    return {
        "enabled": enabled(),
        "dir": str(settings.tree_dir),
        "counts": count_entries(),
        "entries": list_entries(40),
        "habits": habits.status(),
    }
