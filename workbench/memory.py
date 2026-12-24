"""记忆回流：把「做完的事」沉淀成可复用的经验，再注回 Agent 的提示词。

这是进化之路 L3。workbench 已经有：
- ``tree.py``   —— 每次运行的原始工作树（流水账）
- ``habits.py`` —— 从运行统计出的「这个用户怎么干活」（行为倾向）

但还缺一环：**做完一件事得到的结论/经验，没有回流成下次能直接用的知识**。
本模块补这一环，形成闭环：:

    执行 → 结论(summary) → 经验卡(insights.md) → 提示词注入 → 下次执行更懂上下文

设计原则：

- **离线提炼**：只读 ``task_runs`` / ``tasks`` 的 summary 与 skill 标记，
  不调模型、零费用、结果确定。摘要里的口令按 runner 口径脱敏。
- **样本门槛**：经验卡少于阈值不进提示词，避免拿一两次巧合当规律。
- **手写补充**：``insights.manual.md`` 里一行一条，原样进提示词（跟 habits 一致）。
- **可关**：``WORKBENCH_MEMORY_INJECT=0`` 只关注入，沉淀照常；总开关跟 tree 走。

这不是"长期记忆"的全部（用户画像在 habits、会话在 messages），而是**执行经验**
这一层的回流，专门解决"同样的坑反复踩、同样的结论反复查"。
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from workbench import runner, skills
from workbench.config import settings
from workbench.db import connection, kv_get, kv_set

MIN_INSIGHTS = 2          # 少于这么多经验卡不进提示词
MAX_LINES = 8             # 进提示词的行数上限
MANUAL_LINES = 6          # 手写区最多带几行
_KEY_INJECT = "memory.insights.inject"

_LOCK = threading.RLock()
_DATA_CACHE: dict[str, Any] = {"stamp": "", "data": None}
_INJECT_CACHE: dict[str, Any] = {"at": 0.0, "value": None}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def enabled() -> bool:
    return bool(settings.tree_enabled)


def inject_enabled() -> bool:
    """记忆回流是否注入提示词：环境变量是硬闸，页面开关存 kv。"""
    if not (settings.tree_enabled and settings.memory_inject):
        return False
    try:
        return kv_get(_KEY_INJECT, "1") != "0"
    except Exception:
        return True


def set_inject(on: bool) -> None:
    kv_set(_KEY_INJECT, "1" if on else "0")
    _INJECT_CACHE["at"] = 0.0


# ---------------------------------------------------------------------------
# 提炼：从库里的执行结论抽经验卡
# ---------------------------------------------------------------------------


def _clean(text: Any, limit: int = 400) -> str:
    raw = runner._redact(str(text or ""))
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw[:limit]


def _insights_from_runs() -> list[dict[str, Any]]:
    """已完成的运行：summary 里带结论的就是一张经验卡。"""
    try:
        rows = connection().execute(
            "SELECT id, task_id, title, summary, status, finished_at FROM task_runs "
            "WHERE status='done' AND summary<>'' ORDER BY id DESC LIMIT 200"
        ).fetchall()
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        summary = _clean(d.get("summary"))
        if len(summary) < 12:
            continue
        # 去掉 Markdown 标题符号，只留结论正文首句
        body = re.sub(r"^#+\s*", "", summary).strip()
        out.append({
            "id": f"run-{d['id']}",
            "task_id": int(d.get("task_id") or 0),
            "title": _clean(d.get("title"), 80),
            "note": body[:220],
            "skill": "",
            "source": "run",
            "at": str(d.get("finished_at") or ""),
        })
    return out


def _insights_from_tasks() -> list[dict[str, Any]]:
    """已完成的任务：summary 或带 skill 标记的描述，补运行的缺口。"""
    seen_skills: set[str] = set()
    for i in _insights_from_runs():
        if i["skill"]:
            seen_skills.add(i["skill"])
    try:
        rows = connection().execute(
            "SELECT id, title, summary, description, metadata, skill FROM tasks "
            "WHERE status='done' ORDER BY id DESC LIMIT 200"
        ).fetchall()
    except Exception:
        # 老库没有 skill 列就降级查询
        try:
            rows = connection().execute(
                "SELECT id, title, summary, description, metadata FROM tasks "
                "WHERE status='done' ORDER BY id DESC LIMIT 200"
            ).fetchall()
        except Exception:
            return []
    out: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        summary = _clean(d.get("summary"))
        skill = ""
        meta = d.get("metadata") or ""
        try:
            skill = str((json.loads(meta) if isinstance(meta, str) else meta or {}).get("skill") or "")
        except (ValueError, TypeError):
            pass
        skill = skill or str(d.get("skill") or "")
        # 有结论，或是带能力标记的任务（即使没 summary，配方本身也是可复用经验）
        note = summary or ("按【" + skill + "】口径完成" if skill else "")
        if not note:
            continue
        out.append({
            "id": f"task-{d['id']}",
            "task_id": int(d["id"]),
            "title": _clean(d.get("title"), 80),
            "note": _clean(note, 220),
            "skill": skill,
            "source": "task",
            "at": "",
        })
    return out


def collect(force: bool = False) -> list[dict[str, Any]]:
    """汇总经验卡，按来源去重（同一任务优先用运行的结论）。进程内缓存。"""
    with _LOCK:
        if not force and _DATA_CACHE["data"] is not None:
            return _DATA_CACHE["data"]
        by_task: dict[int, dict[str, Any]] = {}
        for item in _insights_from_runs() + _insights_from_tasks():
            tid = item["task_id"]
            if tid and tid in by_task:
                # 运行结论优先（source=run）
                if item["source"] == "run" and by_task[tid]["source"] != "run":
                    by_task[tid] = item
                elif not by_task[tid].get("skill") and item.get("skill"):
                    by_task[tid]["skill"] = item["skill"]
                continue
            by_task[tid] = item
        data = sorted(by_task.values(), key=lambda x: x["task_id"], reverse=True)[:100]
        _DATA_CACHE["data"] = data
        return data


def invalidate() -> None:
    """运行收尾/任务完成后调：让下次取经验卡重新读库。"""
    _DATA_CACHE["data"] = None
    _INJECT_CACHE["at"] = 0.0


# ---------------------------------------------------------------------------
# 落盘：insights.md
# ---------------------------------------------------------------------------


def manual_path() -> Path:
    return settings.tree_dir / "insights.manual.md"


def insights_path() -> Path:
    return settings.tree_dir / "insights.md"


def _read_manual() -> list[str]:
    try:
        text = manual_path().read_text(encoding="utf-8")
    except OSError:
        return []
    return [m.group(1).strip() for m in re.finditer(r"(?m)^-\s+(.+)$", text)][:MANUAL_LINES]


def render(items: list[dict[str, Any]]) -> str:
    """渲染给人看的 insights.md。"""
    L = ["# 执行经验（回流）", "", f"最近更新：{_now()}　共 {len(items)} 张经验卡", "",
         "从已完成的任务/运行结论里离线提炼，注入 Agent 提示词。手写补充在 insights.manual.md。", ""]
    if not items:
        L.append("（还没有已完成的结论可沉淀）")
    for item in items:
        tag = f" · {item['skill']}" if item.get("skill") else ""
        who = f"任务 #{item['task_id']}" if item.get("task_id") else item["id"]
        L.append(f"## {who} · {item.get('title') or '（无标题）'}{tag}")
        L.append("")
        L.append(item.get("note", ""))
        L.append("")
    manual = _read_manual()
    if manual:
        L += ["## 手写补充", ""]
        L += [f"- {x}" for x in manual]
        L.append("")
    return "\n".join(L)


def write_insights() -> dict[str, Any]:
    """把经验卡落到 insights.md（原子替换）。"""
    if not enabled():
        return {"ok": False, "why": "disabled"}
    path = insights_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = render(collect(force=True))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)
    return {"ok": True, "path": str(path), "bytes": len(text.encode("utf-8"))}


# ---------------------------------------------------------------------------
# 提示词注入
# ---------------------------------------------------------------------------


def prompt_lines() -> list[str]:
    """进提示词的精简行：手写优先，再补库里提炼的（带任务号）。"""
    lines: list[str] = []
    for x in _read_manual():
        if len(lines) >= MANUAL_LINES:
            break
        lines.append(x)
    for item in collect():
        if len(lines) >= MAX_LINES:
            break
        note = item.get("note") or ""
        skill = f"〔{item['skill']}〕" if item.get("skill") else ""
        lines.append(f"(#{item['task_id']}) {skill}{note}" if item.get("task_id") else f"{skill}{note}")
    return lines[:MAX_LINES]


def prompt_block(query: str = "") -> str:
    """提示词里的记忆小节；关着或样本不足时是空串。

    ``query`` 为当前指令 / 任务标题时，追加一段按相关度召回的分层记忆
    （L1 原子 / L2 场景 / L3 画像，见 memory_layers）；不传则行为与旧版完全一致。
    """
    if not inject_enabled():
        return ""
    lines = prompt_lines()
    if len(lines) < MIN_INSIGHTS:
        return ""
    head = "## 执行经验（从已完成任务回流；与当前指令冲突时以当前指令为准）\n"
    block = "\n" + head + "".join(f"- {line}\n" for line in lines)
    if query:
        try:
            from workbench import memory_layers

            layered = memory_layers.prompt_block(query)
            if layered:
                block += "\n" + layered
        except Exception:
            pass
    return block


def status() -> dict[str, Any]:
    return {
        "enabled": enabled(),
        "inject_enabled": inject_enabled(),
        "insights": len(collect()),
        "prompt_lines": len(prompt_lines()),
        "insights_path": str(insights_path()),
        "manual_path": str(manual_path()),
        "manual_exists": manual_path().is_file(),
        "sample": prompt_lines()[:5],
    }
