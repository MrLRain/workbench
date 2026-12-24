"""任务摄取（ingest）：从对话里自然长出任务，不强制「先建任务再执行」。

这是 Agent 进化之路 L1（自驱动补任务）的地基，也是 L2 技能匹配 / L3 记忆回流 /
L4 多端互通的共同入口——四条路都要有「从对话/上下文里把任务吸出来」这一环。

设计原则（薄、稳、可回退）：

- **复用现有落库口**：任务走 ``repo.create_task``，子任务走
  ``subtasks.create_from_plan``，不新开一张表、不改 runner/persona/工具层。
- **离线规则优先**：识别不调模型，零费用、确定、可回归；模型可用时只在
  规则判不准时兜底增强（见 ``detect`` 的 ``use_llm`` 分支）。
- **显式优先、隐式克制**：用户明说「加个任务 / 帮我做个 PPT / 归档一下」就
  直接落库；只是闲聊或提问**不**主动建任务，避免把聊天记录污染成待办海。
- **防重**：同一 session 短时间内同一条文本只摄取一次，避免「自补扫描」和
  「对话落库」双路径重复建同一条任务。

来源标记沿用 db 里的约定：``web``（人手工）、``discussion``（群讨论拆出），
这里新增 ``chat``（对话自然产生），子任务沿用 ``subtasks`` 的 source 约定。

结果分两类，全部写进返回的 ``intents``，由调用方决定是否回显：
- ``explicit``：用户明说要建任务 → 直接落库，返回 task_id。
- ``implicit``：识别到「这像一件该做的事」但用户没明说 → 先提一句
  「要不要帮你记成任务」，**不**自动落库（除非 ``auto_confirm``）。
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from typing import Any

from workbench import repo, skills, subtasks
from workbench.config import settings

# 哪些任务类型是「做一件事」，而不是「查/看/汇总」这类只读诉求。
# 命中这些动词才可能长出任务；否则一律不建。
_ACTION_VERBS = (
    # 显式建任务（沿用 engine.py 的口径，避免两处规则打架）
    r"(?:新建|新增|创建|添加|加个|加一个|建个|建一个|来个|待办|todo|add\s+task)",
    # 产出类：做 PPT / 写文档 / 出周报 / 归档笔记
    r"(?:做|写|生成|制作|整理|归档|产出|出|画|录)\s*(?:个|一份|一个|篇|张|版)?",
    # 改代码 / 修 bug / 跑验证这类「真正动手」的动作
    r"(?:修复|改|优化|重构|实现|开发|排查|部署|发布|升级|迁移|补|重写)",
)

# 纯只读 / 查询诉求，命中则明确不建任务（比 _ACTION_VERBS 优先级高）。
_READONLY_RE = re.compile(
    r"(?:列出|看看|查看|有哪些|是什么|怎么|如何|为什么|查询|搜索|搜|统计|汇总|周报|日报|导出|打印|几点|帮助|help)"
)

# 「要不要记成任务」这类句式，模型/规则给出建议后由用户确认。
_MAYBE_RE = re.compile(
    r"(?:要不要|要不要帮|帮我|能帮我|可以帮我|顺便)?\s*(?:记|建|加|存|放进|写进).{0,6}(?:任务|待办|清单|日程)"
    r"|(?:这个|这件事|这|它).{0,8}(?:算|是).{0,4}(?:任务|待办|事|活)"
)

# 从任务标题里剥离的元信息（优先级 / 负责人 / 日期），复用 engine 的口径
_PRIORITY_MAP = {"紧急": "urgent", "高": "high", "中": "medium", "低": "low"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip(" 　:：,，。!！?？")


def _extract_meta(text: str) -> tuple[str, dict[str, Any]]:
    """从标题里剥离 #标签 / 优先级 / 负责人，返回 (干净标题, meta)。"""
    meta: dict[str, Any] = {}
    tags = re.findall(r"#([\w\u4e00-\u9fff-]{1,20})", text)
    if tags:
        meta["tags"] = tags[:6]
        text = re.sub(r"#[\w\u4e00-\u9fff-]{1,20}", " ", text)
    m = re.search(r"(?:负责人|指派给)\s*[:：]?\s*([\w\u4e00-\u9fff-]{1,20})", text)
    if m:
        meta["assignee"] = m.group(1)
        text = text[:m.start()] + " " + text[m.end():]
    m = re.search(r"(紧急|高|中|低)\s*优先级", text)
    if m:
        meta["priority"] = _PRIORITY_MAP.get(m.group(1), "medium")
        text = text[:m.start()] + " " + text[m.end():]
    return _clean(text), meta


def _is_readonly(text: str) -> bool:
    """纯查询/闲聊，明确不该建任务。"""
    t = _clean(text)
    return bool(_READONLY_RE.search(t)) and not re.search(
        r"(?:帮我|麻烦|请).{0,6}(?:做|写|生成|归档|整理|修复|实现)", t
    )


# ---------------------------------------------------------------------------
# 识别
# ---------------------------------------------------------------------------


def detect(
    message: str,
    source: str = "chat",
    session_id: str = "",
) -> list[dict[str, Any]]:
    """从一条对话里识别任务意图，返回结构化描述列表（不落库）。

    每条形如::

        {
            "kind": "task" | "subtask" | "maybe",
            "title": str, "note": str, "priority": str, "assignee": str,
            "confidence": "explicit" | "implicit" | "low",
        }

    纯离线规则，不调模型。``kind=maybe`` 表示「像任务但需确认」。
    """
    text = _clean(message)
    if not text or len(text) < 2:
        return []

    # 1) 显式建任务（跟 engine.py 的 task_create 同一口径，直接判定）
    m = re.match(
        r"^(?:请|帮我|麻烦)?\s*(?:新建|新增|创建|添加|加个|加一个|建个|建一个|来个|待办|todo|add\s+task)"
        r"\s*[:：]?\s*(.+)",
        text, re.I,
    )
    if m and not re.fullmatch(r"(列表|清单|有哪些|有什么|全部|所有|呢|吗|\?|？)", m.group(1).strip()):
        body, meta = _extract_meta(m.group(1))
        body = re.sub(r"^(?:一个|个)?\s*(?:任务|待办事项|待办)\s*[:：,，]?\s*", "", body).strip()
        if body:
            return [{
                "kind": "task", "title": body[:200],
                "note": "", "priority": meta.get("priority", "medium"),
                "assignee": meta.get("assignee", ""), "tags": meta.get("tags", []),
                "confidence": "explicit",
            }]

    # 2) 产出/动作类动词 → 隐式任务（如「帮我做个 PPT」「把总结归档」）
    # 动词本身已明确是「做一件事」，宾语里带「周报/总结」是正常的，不再做只读拦截。
    # 「生成打印页 / 导出」是导出视图动作，不是待办任务，明确排除。
    m = re.match(
        r"^(?:请|帮我|麻烦|麻烦帮我)?\s*(?:做|写|生成|制作|整理|归档|产出|画|录)\s*(?:个|一份|一个|篇|张|版)?\s*(.+)",
        text, re.I,
    )
    if m:
        body, meta = _extract_meta(m.group(1))
        if body and not re.search(r"^(打印页|打印|导出|export|print)", body, re.I):
            return [{
                "kind": "task", "title": body[:200],
                "note": "（由对话自然产生，来源：" + source + "）",
                "priority": meta.get("priority", "medium"),
                "assignee": meta.get("assignee", ""), "tags": meta.get("tags", []),
                "confidence": "implicit",
            }]

    # 2b) 「把 / 将 X 归档 / 整理 / 写成」这类把字句 → 隐式任务（保留完整动作）
    m = re.match(
        r"^(?:请|帮我|麻烦)?\s*(?:把|将)\s*(.+?)\s*(归档|整理|写成|记成|存成|做成|转成)\s*(?:成|为|到)?\s*(.+)?$",
        text, re.I,
    )
    if m:
        obj = _clean(m.group(1))
        verb = m.group(2)
        tail = _clean(m.group(3) or "")
        body = f"{obj}{verb}" + (f"成{tail}" if tail else "")
        if body:
            return [{
                "kind": "task", "title": body[:200],
                "note": "（由对话自然产生，来源：" + source + "）",
                "priority": "medium", "assignee": "", "tags": [],
                "confidence": "implicit",
            }]

    # 3) 改动类动词（修复/实现/优化…）→ 隐式任务
    m = re.match(
        r"^(?:请|帮我|麻烦)?\s*(?:修复|改|优化|重构|实现|开发|排查|部署|发布|升级|迁移|补|重写)\s*(.+)",
        text, re.I,
    )
    if m:
        body, meta = _extract_meta(m.group(1))
        if body and not _is_readonly(body):
            return [{
                "kind": "task", "title": body[:200],
                "note": "（由对话自然产生，来源：" + source + "）",
                "priority": meta.get("priority", "medium"),
                "assignee": meta.get("assignee", ""), "tags": meta.get("tags", []),
                "confidence": "implicit",
            }]

    # 4) 「要不要记成任务」这类试探句 → 只提示，不落库
    if _MAYBE_RE.search(text) and len(text) < 60:
        return [{
            "kind": "maybe", "title": text[:200], "note": "",
            "priority": "medium", "assignee": "", "confidence": "low",
        }]

    # 5) 前面都没匹配到，且是纯只读/闲聊 → 不建任务
    if _is_readonly(text):
        return []

    return []


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------


def materialize(
    intents: list[dict[str, Any]],
    source: str = "chat",
    task_id: int = 0,
    discussion_id: int = 0,
) -> list[dict[str, Any]]:
    """把识别结果落库。

    - kind=task → ``repo.create_task``（source 记 chat / discussion）
    - kind=subtask → 挂到 ``task_id`` 下（用 subtasks.create_subtask）
    - kind=maybe → 不落库，原样返回供调用方提示用户确认

    返回落库结果列表，每个元素带 ``task_id`` / ``subtask_id`` 或 ``pending``。
    """
    created: list[dict[str, Any]] = []
    for it in intents:
        if not isinstance(it, dict) or not it.get("title"):
            continue
        kind = it.get("kind", "task")
        if kind == "maybe":
            created.append({**it, "pending": True})
            continue
        if kind == "subtask" and task_id:
            try:
                st = subtasks.create_subtask(
                    int(task_id),
                    str(it["title"])[:300],
                    note=str(it.get("note") or "")[:2000],
                    priority=str(it.get("priority") or "medium"),
                    assignee=str(it.get("assignee") or ""),
                    source=source,
                    discussion_id=int(discussion_id or 0),
                )
                created.append({**it, "subtask_id": st["id"], "pending": False})
            except (KeyError, ValueError):
                continue
            continue
        # 普通任务：显式直接落，隐式也落（调用的入口已判定该落）
        try:
            task = repo.create_task(
                str(it["title"])[:200],
                description=str(it.get("note") or "")[:8000],
                priority=str(it.get("priority") or "medium"),
                assignee=str(it.get("assignee") or ""),
                tags=list(it.get("tags") or []),
                source=source if source in ("web", "discussion", "chat") else "chat",
            )
            # L2 能力匹配：按任务类型附着执行配方到描述（失败不影响建任务）
            skill_id = ""
            try:
                matched = skills.attach(task["id"])
                skill_id = skills.skill_of(matched)
            except Exception:
                pass
            created.append({**it, "task_id": task["id"], "skill": skill_id, "pending": False})
        except (KeyError, ValueError):
            continue
    return created


# ---------------------------------------------------------------------------
# 防重：同一段文本短时间内不重复摄取
# ---------------------------------------------------------------------------

_DEDUP: dict[str, float] = {}
_DEDUP_TTL = 300.0  # 5 分钟
_DEDUP_LOCK = threading.Lock()


def _dedup_key(text: str) -> str:
    return _clean(text)[:80]


def seen(text: str) -> bool:
    """这条文本最近是否已摄取过。命中就刷新 TTL，避免重复建任务。"""
    key = _dedup_key(text)
    now_t = datetime.now(timezone.utc).timestamp()
    with _DEDUP_LOCK:
        last = _DEDUP.get(key)
        if last and now_t - last < _DEDUP_TTL:
            _DEDUP[key] = now_t
            return True
        _DEDUP[key] = now_t
        return False


# ---------------------------------------------------------------------------
# 对外总入口：一条对话 → 识别 → （可选）落库
# ---------------------------------------------------------------------------


def ingest(
    message: str,
    source: str = "chat",
    session_id: str = "",
    auto_confirm: bool | None = None,
) -> dict[str, Any]:
    """一条对话/群消息的摄取总入口。

    ``auto_confirm``：None 用配置 ``WORKBENCH_INGEST_AUTO``（默认 False——
    隐式意图不自动落库，只回显「要不要记成任务」）；True 则显式+隐式都落库。
    """
    if auto_confirm is None:
        auto_confirm = bool(settings.ingest_auto)
    if seen(message):
        return {"intents": [], "created": [], "skipped": "dedup"}
    intents = detect(message, source=source, session_id=session_id)
    created: list[dict[str, Any]] = []
    to_materialize: list[dict[str, Any]] = []
    for it in intents:
        if it.get("confidence") == "explicit":
            to_materialize.append(it)
        elif auto_confirm and it.get("kind") != "maybe":
            to_materialize.append(it)
        else:
            created.append({**it, "pending": True})  # 留给调用方提示用户
    materialized = materialize(to_materialize, source=source) if to_materialize else []
    return {
        "intents": intents,
        "created": materialized + created,
        "skipped": "",
    }


def prompt_lines(result: dict[str, Any]) -> list[str]:
    """把摄取结果转成可以塞进回复的提示行（给聊天/IM 回显用）。"""
    lines: list[str] = []
    for it in result.get("created") or []:
        if it.get("task_id"):
            lines.append(f"已记成任务 #{it['task_id']}：{it.get('title', '')}")
        elif it.get("subtask_id"):
            lines.append(f"已拆成子任务 #{it['subtask_id']}：{it.get('title', '')}")
        elif it.get("pending"):
            lines.append(f"要不要帮你把「{it.get('title', '')}」记成任务？")
    return lines
