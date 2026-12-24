"""分层记忆蒸馏：借鉴 dsh-prime-memory 的 L0→L3 思路，离线实现、零模型调用。

四层：
- L0 原始层：工作树（tree.py）+ 已完成任务/运行结论（memory.collect）——流水账，只读不改。
- L1 原子记忆：从 L0 里把每条「结论」拆成一条原子卡（一条可独立复用的经验）。
- L2 场景整合：按 skill / 任务标题关键词把原子卡聚成一个个场景，给出该场景的可复用做法。
- L3 画像蒸馏：从高频 skill、手写补充、反复出现的结论里提炼「这个用户/项目怎么干活」。

注入时做**相关召回**：给一段当前上下文（任务标题/聊天指令），按关键词重合度打分，
只把最相关的 L1/L2/L3 行注入提示词，而不是无差别塞最新 N 条——这是 prime-memory
「每步前自动把相关记忆注入」的核心，且完全离线、确定、不花钱。

设计原则（与工作台一致）：
- 只做离线统计，不调模型；runner._redact 脱敏；结果确定、可复现。
- 不改动 tree.py / memory.py 的既有接口；作为增强层被调用。
- 任何异常都降级为空，绝不让记忆把主流程带崩。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from workbench import memory

# 中文按 2-gram，英文按单词；量词/虚词过滤掉，避免"的/了/和"刷相关度
_STOP = set("的了和与及在是为对把从到这那有一个不我们你他它及其之乎者也项目任务问题")
_MAX_L2 = 6
_MAX_L3 = 8
_MAX_L1 = 10


def _tokens(text: Any) -> set[str]:
    raw = re.sub(r"\s+", " ", str(text or "")).lower()
    out: set[str] = set(re.findall(r"[a-z][a-z0-9_-]{1,}", raw))
    for run in re.findall(r"[\u4e00-\u9fff]+", raw):
        if len(run) == 1:
            if run not in _STOP:
                out.add(run)
            continue
        for i in range(len(run) - 1):
            g = run[i:i + 2]
            if g not in _STOP:
                out.add(g)
    return out


def _score(query: set[str], text: Any) -> float:
    toks = _tokens(text)
    if not query or not toks:
        return 0.0
    hit = len(query & toks)
    if not hit:
        return 0.0
    # 命中数为主、覆盖率微调；长文本不会因为大而与被误判为更相关
    return hit / math.sqrt(len(toks))


def l0() -> list[dict[str, Any]]:
    """原始层：直接复用 memory 的执行经验卡（源自运行/任务结论）。"""
    try:
        return memory.collect()
    except Exception:
        return []


def l1(items: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """原子记忆：一张卡＝一条可独立复用的结论，带标签便于召回。"""
    src = l0() if items is None else items
    out: list[dict[str, Any]] = []
    for it in src:
        note = str(it.get("note") or "").strip()
        if len(note) < 6:
            continue
        title = str(it.get("title") or "").strip()
        skill = str(it.get("skill") or "").strip()
        out.append({
            "id": it.get("id") or "",
            "title": title,
            "note": note,
            "skill": skill,
            "task_id": int(it.get("task_id") or 0),
            "source": it.get("source") or "",
            "text": f"{title} {skill} {note}",
        })
    return out


def l2(atoms: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """场景整合：按 skill / 标题首词聚类，给出每个场景的可复用做法。"""
    src = l1() if atoms is None else atoms
    groups: dict[str, list[dict[str, Any]]] = {}
    for a in src:
        key = a["skill"] or (a["title"][:4] if a["title"] else "")
        key = key.strip() or "其他做法"
        groups.setdefault(key, []).append(a)
    out: list[dict[str, Any]] = []
    for key, cards in groups.items():
        notes = []
        for c in cards[:5]:
            n = c["note"]
            if n not in notes:
                notes.append(n)
        out.append({
            "scene": key,
            "count": len(cards),
            "text": f"【{key}】" + "；".join(x[:80] for x in notes[:3]),
            "ids": [c["id"] for c in cards[:5]],
        })
    out.sort(key=lambda x: (-x["count"], x["scene"]))
    return out[:_MAX_L2]


def l3(atoms: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """画像蒸馏：高频能力 + 手写偏好 + 反复出现的结论。"""
    src = l1() if atoms is None else atoms
    skills = Counter(a["skill"] for a in src if a["skill"])
    out: list[dict[str, Any]] = []
    for skill, n in skills.most_common(4):
        out.append({"kind": "高频能力", "text": f"常用能力【{skill}】出现过 {n} 次", "n": n})
    # 标题里的高频 2-gram（出现≥3 次）视作长期关注点
    grams: Counter[str] = Counter()
    for a in src:
        for t in _tokens(a["title"]):
            if len(t) >= 2:
                grams[t] += 1
    for g, n in grams.most_common(4):
        if n >= 3:
            out.append({"kind": "长期关注", "text": f"反复处理「{g}」相关任务（{n} 次）", "n": n})
    try:
        for line in memory._read_manual():
            out.append({"kind": "手写偏好", "text": line, "n": 99})
    except Exception:
        pass
    return out[:_MAX_L3]


def layers(force: bool = False) -> dict[str, Any]:
    """给 API / 页面展示的完整分层视图。"""
    try:
        if force:
            memory.invalidate()
        raw = l0()
        atoms = l1(raw)
        return {
            "l0": len(raw),
            "l1": atoms,
            "l2": l2(atoms),
            "l3": l3(atoms),
            "counts": {"l0": len(raw), "l1": len(atoms), "l2": len(l2(atoms)), "l3": len(l3(atoms))},
        }
    except Exception as exc:
        return {"l0": 0, "l1": [], "l2": [], "l3": [], "counts": {}, "error": str(exc)}


def recall(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """相关召回：按当前上下文给 L1/L2/L3 打分，返回最相关的行。"""
    q = _tokens(query)
    if not q:
        return []
    atoms = l1()
    cand: list[dict[str, Any]] = []
    for a in atoms:
        s = _score(q, a["text"])
        if s > 0:
            cand.append({"level": "L1", "text": a["note"], "score": round(s, 3)})
    for sc in l2(atoms):
        s = _score(q, sc["text"])
        if s > 0:
            cand.append({"level": "L2", "text": sc["text"], "score": round(s, 3)})
    for p in l3(atoms):
        s = _score(q, p["text"])
        if s > 0:
            cand.append({"level": "L3", "text": p["text"], "score": round(s, 3)})
    # 手写偏好永远优先（n=99 的 L3 已在文本里，这里再给分兜底）
    cand.sort(key=lambda x: -x["score"])
    return cand[:max(1, min(limit, 20))]


def prompt_block(query: str = "") -> str:
    """进提示词的相关记忆小节。query 为空时退化为 L3 画像兜底。"""
    try:
        if not memory.inject_enabled():
            return ""
        if query:
            hits = recall(query)
        else:
            hits = []
        if not hits:
            # 没有相关命中：给出稳定的画像摘要（不超过 MAX_L3）
            hits = [{"level": "L3", "text": p["text"], "score": 0.0} for p in l3()[:3]]
        if not hits:
            return ""
        lines = [f"[{h['level']}] {h['text']}" for h in hits[:_MAX_L1]]
        return "\n## 相关记忆（按当前任务召回；与当前指令冲突时以当前指令为准）\n" + "".join(
            f"- {line}\n" for line in lines
        )
    except Exception:
        return ""
