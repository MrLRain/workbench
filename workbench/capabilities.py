"""统一能力层：把「分层记忆 / 主题切换 / RAG 检索增强」做成可切换的能力插件。

设计目标
--------
- **一个注册中心**：所有可插拔能力都登记在 ``REGISTRY``，字段自描述（名称 / 说明 /
  作用场景 / 图标 / 默认开关 / 兼容的旧 kv key）。前端「能力中心」页直接读它渲染。
- **一处开关**：``enabled(id)`` / ``set_enabled(id, on)`` 走 db.kv，跨进程、重启保留；
  同时兼容旧开关（memory.insights.inject / WORKBENCH_* 环境变量），老用户不受影响。
- **一处注入**：``context_block(query, scene)`` 是所有「能力注入提示词」的唯一入口。
  engine（单人聊天）、persona（群聊 Agent）、runner（任务执行）三处都调它，
  按 scene 过滤能力、聚合已启用能力产出的提示词小节。切换开关后**下一次调用立即生效**
  （注入点每次都重新读开关，不缓存）。
- **主题是纯前端能力**：``applies_to`` 只含 ``ui``，后端只登记状态；真正换肤仍由
  index.html 的 CSS 变量 + localStorage 负责，能力中心开关控制「主题按钮是否显示」。

边界
----
- 全部离线；RAG 召回复用 codebase.search（本地 hash embedding，不联网）。
- 任何能力出错都降级为空串，绝不让聊天 / 执行失败。
- 不引入新依赖，不改任何工具白名单 / 权限 / 数据范围。

场景 scene
----------
  chat    单人对话（engine._run_llm）
  group   群聊 Agent（persona.system_prompt）
  run     任务执行（runner._context_pack）
  ui      前端页面渲染（主题）
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable

from workbench import db

# ---------------------------------------------------------------------------
# 注册表：能力定义（唯一真相来源）
# ---------------------------------------------------------------------------

# 场景中文名，前端展示用
SCENE_LABELS = {
    "chat": "单人对话",
    "group": "群聊 Agent",
    "run": "任务执行",
    "ui": "界面外观",
}

# provider 签名： (query: str) -> str。返回要注入的提示词小节，空串代表本次无内容。
# kind：inject=提示词注入，record=落盘记录（不注入），ui=纯前端；前端卡片据此标注。
REGISTRY: dict[str, dict[str, Any]] = {
    "memory": {
        "name": "分层记忆",
        "icon": "❖",
        "desc": "把历史对话与执行经验蒸馏成 L0-L3 记忆，按当前指令相关召回后注入，让 Agent 记得住、用得上。",
        "applies_to": ["chat", "group", "run"],
        "default": True,
        "legacy_keys": ["memory.insights.inject"],
        "legacy_env": "WORKBENCH_MEMORY_INJECT",
        "kind": "inject",
    },
    "rag": {
        "name": "RAG 检索增强",
        "icon": "⌕",
        "desc": "对话 / 执行前自动检索当前代码空间，把最相关的代码片段注入上下文，回答代码问题时不再靠猜。",
        "applies_to": ["chat", "group", "run"],
        "default": False,  # 自动召回会改变对话行为，默认关闭，用户按需开启
        "legacy_keys": [],
        "legacy_env": "WORKBENCH_RAG_INJECT",
        "kind": "inject",
    },
    "doc_rag": {
        "name": "文档检索增强",
        "icon": "▤",
        "desc": "对话 / 执行前自动检索文档空间（需求、说明、笔记），把最相关的文档段落注入上下文；RAG 管代码，这里管文档。",
        "applies_to": ["chat", "group", "run"],
        "default": False,  # 与 RAG 一样，自动召回默认关闭
        "legacy_keys": [],
        "legacy_env": "WORKBENCH_DOC_RAG_INJECT",
        "kind": "inject",
    },
    "skills": {
        "name": "技能配方",
        "icon": "◈",
        "desc": "按任务类型自动匹配执行配方（PPT / 归档笔记 / 周报 / 代码修复 / 核对 / 调研，可在 skills.manual.md 手写补充），把方法论与产出约定注入任务执行；关闭后不再匹配、任务里已附着的配方也不再注入。",
        "applies_to": ["run"],
        "default": True,
        "legacy_keys": [],
        "legacy_env": "",
        "kind": "inject",
    },
    "habits": {
        "name": "用户习惯",
        "icon": "☰",
        "desc": "从历史运行离线统计你的工作习惯（常用工具、关注目录、常见意图），样本足够时以「用户习惯」小节注入提示词；只是倾向，冲突时以当前指令为准。",
        "applies_to": ["chat", "group", "run"],
        "default": True,
        "legacy_keys": ["habits.inject"],
        "legacy_env": "WORKBENCH_HABITS_INJECT",
        "kind": "inject",
    },
    "rules": {
        "name": "组内规则",
        "icon": "§",
        "desc": "把「必须怎么做事」变成可配置的三层规则（全员 / 角色 / 本人）。单人对话与任务执行注入全员规则，群聊 Agent 按人员继承关系注入三层规则。",
        "applies_to": ["chat", "group", "run"],
        "default": True,
        "legacy_keys": [],
        "legacy_env": "",
        "kind": "inject",
    },
    "worktree": {
        "name": "工作树记录",
        "icon": "⊞",
        "desc": "每次聊天与任务执行自动落成 tree.md 工作树，是习惯提炼、任务链路与飞书「工作树」导出的原始素材。关闭后不再写新记录（已有记录保留、不再刷新习惯）。",
        "applies_to": ["chat", "run"],
        "default": True,
        "legacy_keys": [],
        "legacy_env": "WORKBENCH_TREE",
        "kind": "record",
    },
    "context": {
        "name": "上下文用量洞察",
        "icon": "📊",
        "desc": "执行台的模型用量明细、输入/输出占比与按 Agent 拆分一目了然；对应 DSH 社区高星的 context 管理插件（能力中心只做登记与安装指引）。",
        "applies_to": ["ui"],
        "default": True,
        "legacy_keys": [],
        "legacy_env": "",
        "kind": "ui",
    },
    "theme": {
        "name": "主题切换",
        "icon": "◐",
        "desc": "7 套配色 × 明暗模式，顶栏「主题」按钮随时换肤，选择本地保存；关闭后隐藏换肤入口，保持当前配色。",
        "applies_to": ["ui"],
        "default": True,
        "legacy_keys": [],
        "legacy_env": "",
        "kind": "ui",
    },
}

KIND_LABELS = {"inject": "提示词注入", "record": "记录落盘", "ui": "界面外观"}

_KEY = "capability.{}.enabled"
# 开关读取缓存：避免每次注入都查库；toggle 后失效
_CACHE: dict[str, dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# 开关：读 / 写（兼容旧 key 与环境变量）
# ---------------------------------------------------------------------------

def _legacy_enabled(meta: dict[str, Any]) -> bool | None:
    """老开关是否存在明确值；有则返回，没有返回 None。"""
    for key in meta.get("legacy_keys") or []:
        try:
            raw = db.kv_get(key, "")
        except Exception:
            raw = ""
        if raw in ("0", "1"):
            return raw == "1"
    env = meta.get("legacy_env") or ""
    if env and os.getenv(env, "").strip() in ("0", "1"):
        return os.getenv(env).strip() == "1"
    return None


def enabled(cap_id: str) -> bool:
    """能力是否启用。新 key 优先；没有新 key 时回退旧开关 / 默认值。"""
    meta = REGISTRY.get(cap_id)
    if not meta:
        return False
    hit = _CACHE.get(cap_id)
    now = time.monotonic()
    if hit and now - hit["at"] < 2.0:  # 2 秒内复用，toggle 会主动清缓存
        return bool(hit["value"])
    try:
        raw = db.kv_get(_KEY.format(cap_id), "")
    except Exception:
        raw = ""
    if raw in ("0", "1"):
        value = raw == "1"
    else:
        legacy = _legacy_enabled(meta)
        value = bool(meta["default"]) if legacy is None else legacy
    _CACHE[cap_id] = {"at": now, "value": value}
    return value


def set_enabled(cap_id: str, on: bool) -> dict[str, Any]:
    """切换能力开关，同步写旧 key 以兼容老代码路径，返回最新状态。"""
    if cap_id not in REGISTRY:
        raise ValueError(f"未知能力：{cap_id}")
    value = "1" if on else "0"
    db.kv_set(_KEY.format(cap_id), value)
    # 同步旧开关：memory 的注入开关与新能力保持一致，避免「能力中心关了、老路径还注入」
    for key in REGISTRY[cap_id].get("legacy_keys") or []:
        try:
            db.kv_set(key, value)
        except Exception:
            pass
    # memory 侧有独立的注入缓存，直接写 kv 不会失效，这里主动同步
    if cap_id == "memory":
        try:
            from workbench import memory as _memory

            _memory.set_inject(on)
        except Exception:
            pass
    # habits 侧有 30 秒注入缓存，直接写 kv 不会立即生效，复用它的 set_inject 清缓存
    if cap_id == "habits":
        try:
            from workbench import habits as _habits

            _habits.set_inject(on)
        except Exception:
            pass
    # rag 自动召回的旧环境变量无法回写，但新 key 优先，不影响
    _CACHE.pop(cap_id, None)
    return status_one(cap_id)


def status_one(cap_id: str) -> dict[str, Any]:
    meta = REGISTRY[cap_id]
    kind = meta.get("kind") or "inject"
    return {
        "id": cap_id,
        "name": meta["name"],
        "icon": meta["icon"],
        "desc": meta["desc"],
        "applies_to": list(meta["applies_to"]),
        "applies_to_labels": [SCENE_LABELS.get(s, s) for s in meta["applies_to"]],
        "enabled": enabled(cap_id),
        "default": bool(meta["default"]),
        "kind": kind,
        "kind_label": KIND_LABELS.get(kind, kind),
        "dsh": _dsh_info(cap_id),
    }


def _dsh_info(cap_id: str) -> dict[str, Any]:
    """能力对应的 DSH 插件信息（当前绑定 / 是否已装 / 候选项）。"""
    try:
        from workbench import dsh_bindings

        return dsh_bindings.info(cap_id)
    except Exception:
        return {}


def all_status() -> dict[str, Any]:
    items = [status_one(cid) for cid in REGISTRY]
    return {
        "capabilities": items,
        "scenes": SCENE_LABELS,
        "enabled_count": sum(1 for x in items if x["enabled"]),
    }


# ---------------------------------------------------------------------------
# 能力产出：每个 provider 返回一段可注入的提示词（空串 = 本次无内容）
# ---------------------------------------------------------------------------

def _memory_block(query: str) -> str:
    try:
        from workbench import memory

        return memory.prompt_block(query).strip()
    except Exception:
        return ""


_RAG_LAST: dict[str, float] = {}  # 简单节流：同一进程 3 秒内不重复检索同一 query


def _rag_block(query: str, scene: str = "chat") -> str:
    query = (query or "").strip()
    if not query:
        return ""
    # 节流按 (场景, query) 隔离：同一场景短时间重复触发才拦，不同场景互不干扰
    key = f"{scene}|{query}"
    now = time.monotonic()
    if now - _RAG_LAST.get(key, 0.0) < 3.0:
        return ""
    _RAG_LAST[key] = now
    try:
        from workbench import codebase

        hits = codebase.search(query, top_k=3)
    except Exception:
        return ""
    if not hits:
        return ""
    lines = ["## 代码检索（RAG 自动召回；仅供参考，落地前请实读文件确认）"]
    for h in hits:
        path = str(h.get("path") or "")
        loc = f"{path}:{h.get('start_line')}-{h.get('end_line')}"
        snippet = str(h.get("snippet") or "").strip()
        if len(snippet) > 700:
            snippet = snippet[:700]
        lines.append(f"- {loc}\n  {snippet}")
    return "\n" + "\n".join(lines) + "\n"


# provider 统一签名：(query, scene) -> str
def _skills_block(query: str, scene: str = "run") -> str:
    """按任务标题 / 描述匹配执行配方；已在描述里附着的配方不重复注入。"""
    text = (query or "").strip()
    if not text:
        return ""
    try:
        from workbench import skills

        if skills.MARK_BEGIN in text:
            return ""
        skill = skills.match(text)
        return skills.render(skill).strip() if skill else ""
    except Exception:
        return ""


def _habits_block(query: str, scene: str = "chat") -> str:
    try:
        from workbench import habits

        return habits.prompt_block().strip()
    except Exception:
        return ""


def _rules_block(query: str, scene: str = "chat") -> str:
    """全员规则小节。群聊场景由 persona 按人员继承层级注入完整规则，这里不重复。"""
    if scene == "group":
        return ""
    try:
        from workbench import rules

        return rules.global_block().strip()
    except Exception:
        return ""


_DOC_LAST: dict[str, float] = {}  # 文档召回节流，按 (场景, query) 隔离


def _doc_rag_block(query: str, scene: str = "chat") -> str:
    query = (query or "").strip()
    if not query:
        return ""
    key = f"{scene}|{query}"
    now = time.monotonic()
    if now - _DOC_LAST.get(key, 0.0) < 3.0:
        return ""
    _DOC_LAST[key] = now
    try:
        from workbench import docs

        hits = docs.search(query, k=3)
    except Exception:
        return ""
    if not hits:
        return ""
    lines = ["## 文档检索（文档库自动召回；仅供参考，落地前请按位置实读原文确认）"]
    for h in hits:
        loc = str(h.get("locator") or h.get("doc") or "")
        snippet = str(h.get("snippet") or "").strip()
        if len(snippet) > 700:
            snippet = snippet[:700]
        lines.append(f"- {loc}\n  {snippet}")
    return "\n" + "\n".join(lines) + "\n"


_PROVIDERS: dict[str, Callable[[str, str], str]] = {
    "memory": lambda q, s: _memory_block(q),
    "rag": lambda q, s: _rag_block(q, s),
    "doc_rag": lambda q, s: _doc_rag_block(q, s),
    "skills": lambda q, s: _skills_block(q, s),
    "habits": lambda q, s: _habits_block(q, s),
    "rules": lambda q, s: _rules_block(q, s),
    # worktree 是记录类能力（无提示词产出），theme 是纯前端能力，ui 场景由前端处理
}


# ---------------------------------------------------------------------------
# 统一注入入口
# ---------------------------------------------------------------------------

def context_block(query: str = "", scene: str = "chat",
                  without: tuple[str, ...] | None = None) -> str:
    """按场景聚合已启用能力产出的提示词小节。

    ``query`` 是当前指令 / 任务标题，用于记忆相关召回与 RAG 检索。
    ``without`` 跳过指定能力（角色技能配方命中时跳过全局技能匹配，避免双注入）。
    能力按注册表顺序产出，标题自带 Markdown 小节名，这里只做拼接与去空行。
    任一能力异常已被各自 provider 吞掉，整体不会再抛错。
    """
    parts: list[str] = []
    for cap_id, meta in REGISTRY.items():
        if scene not in meta.get("applies_to", []):
            continue
        if without and cap_id in without:
            continue
        if not enabled(cap_id):
            continue
        provider = _PROVIDERS.get(cap_id)
        if not provider:
            continue
        try:
            text = (provider(query, scene) or "").strip()
        except Exception:
            text = ""
        if text:
            parts.append(text)
    if not parts:
        return ""
    return "\n".join(parts)


def camel_name(cap_id: str) -> str:
    """给前端用的稳健 id（当前 id 已是合法短名，保留工具函数便于扩展）。"""
    return cap_id.replace("-", "_")
