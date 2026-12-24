"""能力 ↔ DSH 插件对应关系：列出每项能力对应哪个 DSH 插件，并支持换绑。

工作台的能力（分层记忆 / RAG / 技能配方 / …）都是 Python/CSS 原生实现，不直接加载
JS/TS 的 DSH 插件。这里维护一份「对应关系」登记：

- 每项能力有默认对应的 DSH 插件（借鉴来源 / 等价能力）与若干候选项；
- 换绑结果持久化到 db.kv（key = ``capability.<id>.dsh_plugin``），重启保留；
- 自动扫描本机 ``~/.dsh/profiles/*/package.json`` 得到已安装插件（版本 / 描述 / profile），
  页面据此标注「已安装 / 未安装」并生成安装命令；
- 纯只读探测 + 本地读写，不联网、不执行任何 DSH 代码。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from workbench import db

_KEY = "capability.{}.dsh_plugin"

_PLUGIN_RE = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-zA-Z0-9][a-zA-Z0-9._-]*(?:/[a-zA-Z0-9][a-zA-Z0-9._-]*)?$")

# 每项能力的默认对应插件 + 候选。desc 写死一份，未安装时页面也能看到说明（不联网查 npm）。
CAP_DSH: dict[str, dict[str, Any]] = {
    "memory": {
        "default": "dsh-prime-memory",
        "role": "L0~L3 分层蒸馏记忆（工作台分层记忆即借鉴它的管线）",
        "candidates": [
            {"id": "dsh-prime-memory", "desc": "L0~L3 分层蒸馏记忆：自动捕获对话、抽取原子记忆、整合场景块、蒸馏画像并召回注入"},
            {"id": "dsh-context-memory", "desc": "跨会话记忆：记住 / 召回 / 复核，而不是假设"},
            {"id": "dsh-plugin-memory", "desc": "长期记忆：跨会话 Markdown 记忆 + soul/persona 文件"},
            {"id": "dsh-experience-memory", "desc": "全局热记忆 + 按需经验库，FTS5 检索 + WebUI 卡片"},
            {"id": "dsh-umem-one", "desc": "SQLite 单文件记忆 + 本地 embedding/MaxSim，分层会话/全局记忆"},
            {"id": "00080000/dsh-project-memory", "desc": "读取时项目记忆插件（DSH 插件市场目录）"},
        ],
    },
    "rag": {
        "default": "@puwenhui/dsh-rag-kb",
        "role": "本地知识检索（工作台 RAG 走本地 hash embedding，不联网）",
        "candidates": [
            {"id": "@puwenhui/dsh-rag-kb", "desc": "RAG 知识库：混合检索（向量 + FTS5）+ 重排 + 引用溯源"},
            {"id": "dsh-kb-rag", "desc": "文献知识库：PDF / Zotero 索引进 SQLite，返回章节、页码、DOI"},
            {"id": "dsh-search-index", "desc": "会话检索：标题 / 内容 FTS5 双模式，独立索引"},
            {"id": "@kai232/dsh-rag", "desc": "本地知识库，逐条可溯源检索（仅兼容 dsh 0.1.1-rc.2，0.2.x 装不上）"},
        ],
    },
    "doc_rag": {
        "default": "dsh-kb-rag",
        "role": "文档 / 知识库检索（工作台这里是文档空间召回）",
        "candidates": [
            {"id": "dsh-kb-rag", "desc": "文献知识库：PDF / Zotero 索引进 SQLite，返回章节、页码、DOI"},
            {"id": "@puwenhui/dsh-rag-kb", "desc": "RAG 知识库：混合检索（向量 + FTS5）+ 重排 + 引用溯源"},
            {"id": "@kai232/dsh-rag", "desc": "本地知识库，逐条可溯源检索（仅兼容 dsh 0.1.1-rc.2，0.2.x 装不上）"},
        ],
    },
    "skills": {
        "default": "dsh-skill-manage",
        "role": "任务配方 / 方法论沉淀（工作台按任务类型匹配执行配方）",
        "candidates": [
            {"id": "dsh-skill-manage", "desc": "Agent 自管理的程序性记忆：在 ~/.dsh/skills 创建 / 修补 / 启停 / 删除 skills"},
            {"id": "@michengai/dsh-skills-manager", "desc": "DSH Skills Manager：统一加载并安全管理本机 Agent Skills"},
            {"id": "dsh-skills-marketplace", "desc": "技能市场：按仓库地址 + 分支 + 稀疏路径拉取技能到 ~/.dsh/skills"},
            {"id": "dsh-mnemon", "desc": "可组合上下文：分层记忆 + 自进化 skills"},
        ],
    },
    "habits": {
        "default": "dsh-agent-persona",
        "role": "使用偏好 / 经验沉淀（工作台从历史运行离线统计习惯）",
        "candidates": [
            {"id": "dsh-agent-persona", "desc": "工作区人格 / 系统提示，可按工作区路径或会话作用域生效"},
            {"id": "dsh-prime-memory", "desc": "L0~L3 分层蒸馏记忆（L3 即长期画像）"},
            {"id": "dsh-context-memory", "desc": "跨会话记忆：记住 / 召回 / 复核"},
            {"id": "dsh-experience-memory", "desc": "全局热记忆 + 按需经验库（仅兼容 dsh 0.1.x，0.2.x 装不上）"},
        ],
    },
    "rules": {
        "default": "dsh-workspace-rules",
        "role": "必须怎么做事（工作台是全员 / 角色 / 本人三层规则）",
        "candidates": [
            {"id": "dsh-workspace-rules", "desc": "按工作区管理项目规则（CLAUDE.local.md / CLAUDE.md），带设置面板与待确认区"},
            {"id": "dsh-agent-persona", "desc": "工作区人格 / 系统提示，按工作区或会话作用域生效"},
        ],
    },
    "worktree": {
        "default": "@suifei/dsh-ai-team",
        "role": "追加式工作流水（工作台每次聊天 / 执行落 tree.md 工作树）",
        "candidates": [
            {"id": "@suifei/dsh-ai-team", "desc": "文渊阁 AI Team：并发项目、任务、线程、收件箱与追加式团队账本"},
            {"id": "dsh-search-index", "desc": "会话检索：标题 / 内容 FTS5 双模式，可回溯历史会话"},
        ],
    },
    "context": {
        "default": "bowenliang123/dsh-context",
        "role": "上下文用量洞察与管理（工作台执行台的「用量明细」面板即对应它的 context dashboard）",
        "candidates": [
            {"id": "bowenliang123/dsh-context", "desc": "上下文洞察与管理：context dashboard、用量与分配一览"},
            {"id": "GooodWei/context-vista", "desc": "右侧悬浮栏 + /context 命令：环形图实时展示上下文 token 用量与分配，支持费用估算"},
            {"id": "HOWILLMAKEIT/dsh-model-context-catalog", "desc": "一键匹配模型上下文窗口，展示容量来源，支持批量配置与手动编辑"},
            {"id": "Chang-Tong/dsh-unified-context", "desc": "统一上下文：迁移 pi / opencode / codex / claude-code 等多端会话上下文"},
        ],
    },
    "theme": {
        "default": "dsh-claude-style",
        "role": "界面换肤（工作台 7 套配色借鉴它的配色思路）",
        "candidates": [
            {"id": "dsh-claude-style", "desc": "Claude Code Desktop 风格主题：DSH Web GUI 视觉与交互改造"},
            {"id": "@smalltailqwq/dsh-client-ui-skin-maid-atelier", "desc": "女仆工坊皮肤：藏青蕾丝 + 鲸鱼女仆侧栏"},
            {"id": "@solvashq/dsh-theme", "desc": "主题调色板、DIY 颜色、字体、明暗与字号"},
            {"id": "dsh-theme-center", "desc": "主题中心：精选主题画廊、一键切换、自定义壁纸、导入导出"},
            {"id": "dsh-theme-tuner", "desc": "主题微调：挂在系统外观设置下的自定义面板"},
        ],
    },
}

_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_CACHE_TTL = 5.0

# 皮肤 CSS 缓存（set_binding 换绑主题插件时立即失效）
_SKIN_CACHE: dict[str, Any] = {"css": None, "at": 0.0}
_SKIN_TTL = 10.0
# 皮肤素材定位 / 字节缓存（文件名是内容哈希，不可变，可放心缓存）
_SKIN_DIR_CACHE: dict[str, Path] = {}
_SKIN_ASSET_CACHE: dict[str, tuple[bytes, str]] = {}


def dsh_home() -> Path:
    raw = os.environ.get("WORKBENCH_DSH_HOME", "").strip() or os.environ.get("DSH_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".dsh"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def installed(refresh: bool = False) -> list[dict[str, Any]]:
    """扫描本机 DSH profiles，返回已安装插件（按包名合并多 profile）。"""
    now = time.time()
    if not refresh and _CACHE["data"] is not None and now - _CACHE["at"] < _CACHE_TTL:
        return list(_CACHE["data"])
    merged: dict[str, dict[str, Any]] = {}
    root = dsh_home() / "profiles"
    try:
        dirs = sorted([p for p in root.iterdir() if p.is_dir()])
    except Exception:
        dirs = []
    for prof in dirs:
        pkg = _read_json(prof / "package.json")
        if not pkg:
            continue
        deps = pkg.get("dependencies") if isinstance(pkg.get("dependencies"), dict) else {}
        profile_meta = (pkg.get("dsh") or {}).get("profile") if isinstance(pkg.get("dsh"), dict) else {}
        bundles = profile_meta.get("bundles") if isinstance(profile_meta, dict) else []
        names: list[str] = list(deps.keys()) + [b for b in (bundles or []) if isinstance(b, str)]
        for name in dict.fromkeys(names):
            if not name:
                continue
            mod_pkg = _read_json(prof / "node_modules" / name / "package.json")
            version = str(mod_pkg.get("version") or deps.get(name) or "")
            desc = str(mod_pkg.get("description") or "")
            entry = merged.setdefault(name, {
                "name": name,
                "version": "",
                "description": "",
                "profiles": [],
                "official": name.startswith("@deepseek-ai/"),
                "declared": False,
            })
            if version and not entry["version"]:
                entry["version"] = version
            if desc and not entry["description"]:
                entry["description"] = desc
            if prof.name not in entry["profiles"]:
                entry["profiles"].append(prof.name)
            # package.json dependencies 里显式列出的才算「显式安装」，bundle 自带的记为内置
            if name in deps:
                entry["declared"] = True
    rows = sorted(merged.values(), key=lambda x: (x["official"], not x["declared"], x["name"].lower()))
    _CACHE.update({"at": now, "data": rows})
    return list(rows)


def _installed_index() -> dict[str, dict[str, Any]]:
    return {x["name"].lower(): x for x in installed()}


def plugin_id(cap_id: str) -> str:
    try:
        raw = db.kv_get(_KEY.format(cap_id), "").strip()
    except Exception:
        raw = ""
    if raw:
        return raw
    meta = CAP_DSH.get(cap_id) or {}
    return str(meta.get("default") or "")


def _info_by_id(pid: str, idx: dict[str, dict[str, Any]]) -> dict[str, Any]:
    pid = str(pid or "").strip()
    inst = idx.get(pid.lower())
    return {
        "plugin": pid,
        "installed": bool(inst),
        "version": inst["version"] if inst else "",
        "description": (inst["description"] if inst and inst["description"] else ""),
        "profiles": inst["profiles"] if inst else [],
    }


def info(cap_id: str) -> dict[str, Any]:
    """某能力的 DSH 对应信息：当前绑定 + 是否已装 + 候选项 + 安装命令 + 本机已装列表。"""
    meta = CAP_DSH.get(cap_id)
    if meta is None:
        return {}
    idx = _installed_index()
    pid = plugin_id(cap_id)
    cur = _info_by_id(pid, idx)
    # 当前绑定若未装、描述又不在候选里，从候选里补描述
    if not cur["description"]:
        for c in meta.get("candidates") or []:
            if c["id"].lower() == pid.lower():
                cur["description"] = c["desc"]
                break
    cands: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in meta.get("candidates") or []:
        cid = str(c["id"])
        seen.add(cid.lower())
        row = _info_by_id(cid, idx)
        row["desc"] = c.get("desc") or row["description"]
        row["recommended"] = cid.lower() == str(meta.get("default") or "").lower()
        row["current"] = cid.lower() == pid.lower()
        cands.append(row)
    if pid and pid.lower() not in seen:
        row = dict(cur)
        row["desc"] = cur["description"] or "自定义绑定"
        row["recommended"] = False
        row["current"] = True
        cands.insert(0, row)
    # 本机已装但不在候选里的插件，也放进「可换」列表
    others = [
        {
            "name": x["name"], "version": x["version"], "desc": x["description"],
            "official": x["official"], "declared": x["declared"],
        }
        for x in installed()
        if not x["official"] and x["name"].lower() not in seen
    ]
    command = "" if cur["installed"] or not pid else f"dsh plugin --profile web add {pid}"
    return {
        "config_cap": cap_id,
        "plugin": pid,
        "default": str(meta.get("default") or ""),
        "is_default": pid.lower() == str(meta.get("default") or "").lower(),
        "role": str(meta.get("role") or ""),
        "installed": cur["installed"],
        "version": cur["version"],
        "description": cur["description"] or "（本机未安装，暂无说明）",
        "profiles": cur["profiles"],
        "command": command,
        "candidates": cands,
        "other_installed": others,
        "dsh_home": str(dsh_home()),
    }


def all_info() -> dict[str, Any]:
    return {
        "capabilities": {cid: info(cid) for cid in CAP_DSH},
        "installed": [x for x in installed() if not x["official"]],
    }


def _check_cap(cap_id: str) -> str:
    cid = str(cap_id or "").strip()
    if cid not in CAP_DSH:
        raise ValueError(f"未知能力：{cid}")
    return cid


def set_binding(cap_id: str, plugin: str) -> dict[str, Any]:
    """换绑某能力对应的 DSH 插件；传空串表示恢复默认。"""
    cid = _check_cap(cap_id)
    value = str(plugin or "").strip()
    if value in ("__default__",):
        value = ""
    if value and (len(value) > 120 or not _PLUGIN_RE.match(value)):
        raise ValueError("插件名只能是 npm 包名（如 dsh-prime-memory / @scope/pkg）或 owner/repo")
    default = str(CAP_DSH[cid].get("default") or "")
    if value and value.lower() == default.lower():
        value = ""  # 与默认一致就不额外写覆盖
    if value:
        db.kv_set(_KEY.format(cid), value)
    else:
        try:
            db.kv_set(_KEY.format(cid), "")
        except Exception:
            pass
    if cid == "theme":
        _SKIN_CACHE.update({"css": None, "at": 0.0})  # 换绑立即生效，不等 TTL
    return info(cid)


# ---------------------------------------------------------------------------
# 皮肤接入：从本机已装的 DSH 皮肤插件提取样式 + 生成工作台变量桥接。
# 之前「更换」只登记对应关系，界面毫无变化；现在主题能力绑定的皮肤插件
# 已安装时，会把插件 lib/client.js 内嵌的 CSS 提取出来（选择器改写为
# :root[data-theme="dshskin"]），并按皮肤调色板生成 --bg/--panel/--ink
# 等工作台变量的亮 / 暗两套桥接，前端作为动态主题「DSH 皮肤」接入。
# ---------------------------------------------------------------------------

def _plugin_dir(pid: str) -> Path | None:
    """在本机 DSH profiles 里定位插件目录（package.json name 精确匹配）。"""
    name = str(pid or "").strip()
    if not name:
        return None
    root = dsh_home() / "profiles"
    try:
        dirs = sorted([p for p in root.iterdir() if p.is_dir()])
    except Exception:
        return None
    for prof in dirs:
        cand = prof / "node_modules" / name
        pkg = _read_json(cand / "package.json")
        if pkg and str(pkg.get("name") or "").lower() == name.lower():
            return cand
        # npm scope 目录可能整体软链 / 嵌套，兜底按目录名匹配
        if cand.exists() and pkg:
            return cand
    return None


def _js_unescape(s: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), s)


def _hex7(c: str) -> str:
    """取 hex 前 7 位（去掉 alpha 通道）；非法输入返回空串。"""
    c = str(c or "").strip()
    return c[:7] if re.fullmatch(r"#[0-9a-fA-F]{6,8}", c) else ""


def _blend(fg: str, bg: str, alpha: float) -> str:
    """fg 以 alpha 透明度叠在 bg 上，返回 #rrggbb。"""
    f, b = _hex7(fg), _hex7(bg)
    if not f or not b:
        return bg or "#888888"

    def ch(fs: str, bs: str) -> int:
        return max(0, min(255, round(int(fs, 16) * alpha + int(bs, 16) * (1 - alpha))))

    return "#%02x%02x%02x" % (ch(f[1:3], b[1:3]), ch(f[3:5], b[3:5]), ch(f[5:7], b[5:7]))


def _lum(c: str) -> float:
    h = _hex7(c)
    if not h:
        return 0.0
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lin = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in (r, g, b)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _darken(c: str, target_lum: float = 0.40) -> str:
    """浅色模式下的粉彩状态色压暗到可读亮度（对比白底）。"""
    h = _hex7(c)
    if not h or _lum(h) <= target_lum:
        return h or c
    scale = target_lum / max(_lum(h), 0.01)
    scale = max(scale, 0.35)
    r, g, b = (int(h[i:i + 2], 16) for i in (1, 3, 5))
    return "#%02x%02x%02x" % (
        max(0, min(255, round(r * scale))),
        max(0, min(255, round(g * scale))),
        max(0, min(255, round(b * scale))),
    )


def _parse_vars(block: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in block.split(";"):
        if ":" not in part:
            continue
        k, _, v = part.partition(":")
        out[k.strip()] = v.strip()
    return out


def _extract_css_text(pid: str) -> tuple[str, dict[str, Any]]:
    """从插件 lib/client.js 提取内嵌 CSS 与 skin.json 元信息；失败返回 ("", {})。

    同时解析 skinAssetUrl 素材常量、JS 注入的 --xxx-art 图片变量与立绘 src，
    这些不在 CSS 字面量里（由运行时 setProperty / createElement 补上），
    缺了它们皮肤就只剩配色、没有插画装饰。
    """
    pdir = _plugin_dir(pid)
    if pdir is None:
        return "", {}
    skin = _read_json(pdir / "skin.json")
    attr = str(skin.get("bodyAttr") or "").strip()
    client = pdir / "lib" / "client.js"
    if not attr or not client.exists():
        return "", {}
    try:
        src = client.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return "", {}
    blocks: list[str] = []
    for m in re.finditer(r'const css\$\d+ = "((?:[^"\\]|\\.)*)"', src):
        raw = m.group(1)
        if attr in raw:
            blocks.append(_js_unescape(raw))
    if not blocks:
        # 反引号模板串嵌入（tagged .css`` 形式，如 dsh-claude-style）；
        # 带 ${...} 插值的块无法静态还原，跳过
        for m in re.finditer(r'`((?:[^`\\]|\\.)*)`', src):
            raw = m.group(1)
            if attr in raw and "${" not in raw and ":" in raw and "{" in raw:
                blocks.append(raw)
    if not blocks:
        return "", {}
    meta = {
        "name": str(skin.get("name") or pid),
        "accent": _hex7(str(skin.get("accent") or "")) or "#9bb0e1",
        "attr": attr,
    }
    # skin.json 的 id（如 maid-atelier）是素材 URL 前缀，与包名不同
    skin_id = str(skin.get("id") or "").strip()
    if skin_id:
        assets = {
            m.group(1): f"/skin-assets/{skin_id}/{m.group(2)}"
            for m in re.finditer(
                r'const ([A-Z][A-Z0-9_]+)\s*=\s*skinAssetUrl\("([^"]+)"\)', src)
        }
        # JS setProperty 注入的图片变量（url(`${CONST}`) 直引 + 明暗双值 next 形式）
        art: dict[str, dict[str, str]] = {}
        for m in re.finditer(
                r'setProperty\("(--[\w-]+)",\s*`url\(\$\{([A-Z][A-Z0-9_]+)\}\)`\)', src):
            if m.group(2) in assets:
                art[m.group(1)] = {"light": assets[m.group(2)], "dark": assets[m.group(2)]}
        mp = re.search(
            r'hasAttribute\("data-ds-dark-theme"\)\s*\?\s*([A-Z][A-Z0-9_]+)\s*:\s*([A-Z][A-Z0-9_]+)',
            src)
        if mp and mp.group(1) in assets and mp.group(2) in assets:
            for m in re.finditer(r'setProperty\("(--[\w-]+)",\s*next\s*\)', src):
                art[m.group(1)] = {"dark": assets[mp.group(1)], "light": assets[mp.group(2)]}
        if art:
            meta["art"] = art
        # 动态创建的立绘 <img data-maid-character="left|right|vision"> 的 src
        chars: dict[str, str] = {}
        for m in re.finditer(r'dataset\.maidCharacter\s*=\s*"(\w+)"', src):
            sm = re.search(r'\.src\s*=\s*([A-Z][A-Z0-9_]+)', src[m.end():m.end() + 300])
            if sm and sm.group(1) in assets:
                chars[m.group(1)] = assets[sm.group(1)]
        if chars:
            meta["characters"] = chars
    return "\n".join(blocks), meta


def _find_skin_dir(skin_id: str) -> Path | None:
    """按 skin.json 的 id 字段定位插件目录（结果缓存，素材文件名不可变）。"""
    sid = str(skin_id or "").strip().lower()
    if not sid or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", sid):
        return None
    cached = _SKIN_DIR_CACHE.get(sid)
    if cached is not None and cached.exists():
        return cached
    root = dsh_home() / "profiles"
    try:
        profiles = [p for p in root.iterdir() if p.is_dir()]
    except Exception:
        return None
    for prof in profiles:
        nm = prof / "node_modules"
        if not nm.is_dir():
            continue
        for cand in nm.glob("*/skin.json"):
            skin = _read_json(cand)
            if str(skin.get("id") or "").lower() == sid:
                _SKIN_DIR_CACHE[sid] = cand.parent
                return cand.parent
    for prof in profiles:
        nm = prof / "node_modules"
        if not nm.is_dir():
            continue
        for cand in nm.glob("*/*/skin.json"):
            skin = _read_json(cand)
            if str(skin.get("id") or "").lower() == sid:
                _SKIN_DIR_CACHE[sid] = cand.parent
                return cand.parent
    return None


def skin_asset(skin_id: str, fname: str) -> tuple[bytes, str] | None:
    """按 manifest 白名单返回皮肤插件的 runtime 素材字节；拒绝越权/未知文件。"""
    if not re.fullmatch(r"[a-f0-9]{64}\.(?:png|webp)", str(fname or "")):
        return None
    cached = _SKIN_ASSET_CACHE.get(f"{skin_id}/{fname}")
    if cached:
        return cached
    pdir = _find_skin_dir(skin_id)
    if pdir is None:
        return None
    try:
        # manifest.json 是文件名字符串数组（不是 dict，不能用 _read_json）
        manifest = json.loads(
            (pdir / "assets" / "runtime" / "manifest.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(manifest, list) or fname not in manifest:
        return None
    try:
        data = (pdir / "assets" / "runtime" / fname).read_bytes()
    except Exception:
        return None
    item = (data, "image/webp" if fname.endswith(".webp") else "image/png")
    _SKIN_ASSET_CACHE[f"{skin_id}/{fname}"] = item
    return item


def _palette(css: str, attr: str, accent: str) -> dict[str, dict[str, str]]:
    """从亮 / 暗两个规则块提取皮肤调色板，映射到工作台变量。"""

    def grab(dark: bool) -> dict[str, str]:
        sel = f"body[{attr}]" + ("[data-ds-dark-theme]" if dark else "")
        m = re.search(re.escape(sel) + r"\{([^}]*)\}", css)
        return _parse_vars(m.group(1)) if m else {}

    def pick(v: dict[str, str], *keys: str, default: str = "") -> str:
        for k in keys:
            val = _hex7(v.get(k, ""))
            if val:
                return val
        return default

    # 皮肤自带完整调色板（如女仆工坊）走提取；只有 accent 的（如 claude-style，
    # 配色继承 DSH 基础主题）走中性降级，brand 用 skin.json 的 accent 着色
    light_v = grab(False)
    has_palette = bool(_hex7(light_v.get("color", "")) and _hex7(light_v.get("background-color", "")))
    neutral = {
        False: {"bg": "#f7f6f4", "panel": "#ffffff", "ink": "#2b2926", "muted": "#7d7873",
                "line": "#e5e2de", "ok": "#4e9a6f", "warn": "#a97b2e", "danger": "#b23b4b",
                "shadow": "0 18px 54px #1a1a1a1f, 0 2px 8px #1a1a1a14"},
        True: {"bg": "#171513", "panel": "#211f1c", "ink": "#ede8e3", "muted": "#a59d95",
               "line": "#3a3631", "ok": "#79cca4", "warn": "#dfae5a", "danger": "#e87272",
               "shadow": "0 18px 58px #00000061, 0 2px 10px #0000004d"},
    }

    def build(v: dict[str, str], dark: bool) -> dict[str, str]:
        n = neutral[bool(dark)]
        if not has_palette:
            # accent 驱动降级：中性底 + accent brand，状态色用中性默认
            ink, bg, panel = n["ink"], n["bg"], n["panel"]
            muted, ok, warn, danger = n["muted"], n["ok"], n["warn"], n["danger"]
            shadow = n["shadow"]
        else:
            ink = pick(v, "color", default=n["ink"])
            bg = pick(v, "background-color", default=n["bg"])
        panel = pick(v, "--maid-reading-surface", default=("#0a122a" if dark else "#f9fbff") if has_palette else n["panel"])
        muted = pick(v, "--dsw-alias-label-secondary", "--dsw-alias-label-tertiary",
                     default=("#bdc9e3" if dark else "#4d5d7f") if has_palette else n["muted"])
        ok = pick(v, "--dsw-alias-state-success-primary", default=n["ok"])
        warn = pick(v, "--dsw-alias-state-warn-label", "--dsw-alias-state-warn-primary", default=n["warn"])
        danger = pick(v, "--dsw-alias-state-error-primary", default=n["danger"])
        shadow = str(v.get("--maid-shadow") or n["shadow"])
        brand = accent
        if not dark and _lum(brand) > 0.34:
            brand = _darken(brand, 0.32)
        hover = _blend("#ffffff", brand, 0.14) if dark else _blend("#000000", brand, 0.16)
        return {
            "brand_hover": hover,
            "bg": bg, "panel": panel, "ink": ink, "muted": muted,
            "line": _blend(ink, panel, 0.16),
            "brand": brand, "brand_soft": _blend(brand, panel, 0.16),
            "ok": ok if dark else _darken(ok), "ok_soft": _blend(ok, panel, 0.18),
            "warn": warn if dark else _darken(warn), "warn_soft": _blend(warn, panel, 0.18),
            "danger": danger if dark else _darken(danger), "danger_soft": _blend(danger, panel, 0.18),
            "shadow": shadow,
        }

    light = build(grab(False), dark=False)
    darkv = build(grab(True), dark=True)
    return {"light": light, "dark": darkv}


def skin_meta(cap_id: str = "theme", refresh: bool = False) -> dict[str, Any]:
    """主题能力当前绑定皮肤的元信息（供前端确认可用性与显示名）。

    ``why`` 说明不可用原因：未换绑 / 插件未安装 / 非皮肤插件（缺 skin.json）。
    """
    pid = plugin_id(cap_id)
    if not pid:
        return {"available": False, "why": "未绑定 DSH 插件"}
    pdir = _plugin_dir(pid)
    if pdir is None:
        return {"available": False, "why": f"插件未安装：{pid}"}
    skin = _read_json(pdir / "skin.json")
    if not str(skin.get("bodyAttr") or "").strip():
        return {"available": False, "why": "非皮肤插件（缺 skin.json/bodyAttr），无法提取样式"}
    css = skin_css(cap_id, refresh=refresh)
    if not css:
        return {"available": False, "why": "插件内未找到可提取的皮肤样式"}
    m = re.search(r"/\* skin-name: (.*?) \*/", css)
    accent = re.search(r"/\* skin-accent: (.*?) \*/", css)
    _, meta = _extract_css_text(pid)
    art = meta.get("art") or {}
    return {
        "available": True,
        "name": (m.group(1).strip() if m else "DSH 皮肤"),
        "accent": (accent.group(1).strip() if accent else ""),
        "bytes": len(css),
        # 前端注入装饰层需要的素材信息
        "characters": meta.get("characters") or {},
        "trims": "--maid-top-trim-art" in art,
        "bottom_trim": "--maid-bottom-trim-art" in art,
        "corners": "--maid-sidebar-corner-art" in art,
    }


def skin_css(cap_id: str = "theme", refresh: bool = False) -> str:
    """主题能力绑定皮肤插件的完整 CSS（选择器改写 + 变量桥接）；不可用返回空串。"""
    now = time.time()
    if not refresh and _SKIN_CACHE["css"] is not None and now - _SKIN_CACHE["at"] < _SKIN_TTL:
        return str(_SKIN_CACHE["css"])
    pid = plugin_id(cap_id)
    css_text, meta = ("", {})
    if pid:
        # 绑定（含默认）的插件具备皮肤能力就注入；CSS 只在选中
        # data-theme="dshskin" 时生效，不影响原生七套配色
        css_text, meta = _extract_css_text(pid)
    if not css_text:
        _SKIN_CACHE.update({"css": "", "at": now})
        return ""
    attr = meta.get("attr") or ""
    accent = meta.get("accent") or "#9bb0e1"
    # 调色板必须从「改写前」的 CSS 提取（改写后 body[...] 已不存在）
    pal = _palette(css_text, attr, accent)
    # 选择器改写：暗色在前，避免被亮色规则整体替换
    css_text = css_text.replace(
        f"body[{attr}][data-ds-dark-theme]",
        ':root[data-theme="dshskin"][data-dark="1"]',
    ).replace(
        f"body[{attr}]",
        ':root[data-theme="dshskin"]',
    )
    light, darkv = pal["light"], pal["dark"]
    art = meta.get("art") or {}

    def art_decls(dark: bool) -> str:
        """把 JS 运行时注入的 --xxx-art 图片变量静态还原进根块。"""
        parts = []
        for var, pair in art.items():
            url = (pair.get("dark") if dark else pair.get("light")) or ""
            if url:
                parts.append(f"{var}:url('{url}');")
        return "".join(parts)

    def block(v: dict[str, str], sel: str, scheme: str, dark: bool = False) -> str:
        return (
            f'{sel}{{--bg:{v["bg"]};--panel:{v["panel"]};--ink:{v["ink"]};--muted:{v["muted"]};'
            f'--line:{v["line"]};--brand:{v["brand"]};--brand-soft:{v["brand_soft"]};'
            f'--brand-hover:{v["brand_hover"]};'
            f'--ok:{v["ok"]};--ok-soft:{v["ok_soft"]};--warn:{v["warn"]};--warn-soft:{v["warn_soft"]};'
            f'--danger:{v["danger"]};--danger-soft:{v["danger_soft"]};--shadow:{v["shadow"]};'
            f"{art_decls(dark)}"
            f"color-scheme:{scheme};}}\n"
        )

    touchup = (
        # 覆盖工作台里硬编码的颜色，让皮肤贯穿到主按钮 / 导航 / 输入 / 表格等
        ':root[data-theme="dshskin"] .btn.primary:hover{background:var(--brand-hover);'
        "border-color:var(--brand-hover)}\n"
        ':root[data-theme="dshskin"] .nav button{color:var(--ink)}\n'
        ':root[data-theme="dshskin"] .nav .cnt{background:var(--brand-soft);color:var(--muted)}\n'
        ':root[data-theme="dshskin"] .chatbar input{background:var(--panel)}\n'
        ':root[data-theme="dshskin"] .s-todo{background:var(--brand-soft);color:var(--muted)}\n'
        ':root[data-theme="dshskin"] .bar-row .track{background:var(--brand-soft)}\n'
        ':root[data-theme="dshskin"] table.tbl td{border-bottom-color:var(--line)}\n'
        ':root[data-theme="dshskin"] .brand .badge.dbbadge{background:var(--brand-soft);'
        "color:var(--muted)}\n"
        ':root[data-theme="dshskin"] *{scrollbar-color:var(--line) transparent}\n'
        ':root[data-theme="dshskin"] ::-webkit-scrollbar-track{background:transparent}\n'
        ':root[data-theme="dshskin"] ::-webkit-scrollbar-thumb{background:var(--line);'
        "border-color:transparent}\n"
        ':root[data-theme="dshskin"] ::-webkit-scrollbar-corner{background:transparent}\n'
    )

    # 插件 JS 运行时创建的舞台 / 装饰层（前端注入 DOM）在工作台上的适配：
    # 舞台沉到内容之下，花边浮在最上；立绘与侧栏装饰只在带插画的皮肤生效
    stage_css = ""
    if art:
        stage_css = (
            # 宫殿背景沉底（z=0），工作台内容居中（z=1），
            # 立绘浮在内容之上（z=50），上下蕾丝花边最顶（z=60）
            ':root[data-theme="dshskin"] [data-skin-chrome="character-stage"]'
            "{position:fixed;z-index:0;pointer-events:none}\n"
            ':root[data-theme="dshskin"] .app{position:relative;z-index:1}\n'
            # 立绘层从舞台里独立出来后，补回原本定义在 stage 上的 edge 变量
            ':root[data-theme="dshskin"] [data-skin-chrome="character-span"]'
            "{position:fixed;z-index:50;pointer-events:none;inset:0;"
            "--maid-character-edge:clamp(8px,1.5%,24px)}\n"
            ':root[data-theme="dshskin"] [data-skin-chrome="top-trim"],'
            ':root[data-theme="dshskin"] [data-skin-chrome="bottom-trim"]'
            "{position:fixed;z-index:60}\n"
            # 工作台是面板页：顶部 56px 蕾丝花边 fixed 后会压住顶栏标题与首行内容。
            # 皮肤原设计用 [class*=centerCol]>[data-skin-chrome=top-trim] 在面板页收起它，
            # 但工作台把 top-trim 挂在 body 下，选择器匹配不到 → 花边常驻遮挡。
            # 这里在工作台直接隐藏顶部花边（底部花边保留）。
            ':root[data-theme="dshskin"] [data-skin-chrome="top-trim"]'
            "{display:none!important}\n"
            # 立绘降到水印级透明度（0.18），既能看见又不遮挡任务内容
            ':root[data-theme="dshskin"] [data-maid-character="left"]'
            "{height:62%!important;opacity:.18!important}\n"
            ':root[data-theme="dshskin"] [data-maid-character="right"],'
            ':root[data-theme="dshskin"] [data-maid-character="vision"]'
            "{height:58%!important;opacity:.2!important;visibility:visible!important}\n"
        )
        # 小屏进一步缩小立绘，避免遮挡内容
        stage_css += (
            '@media (max-width:1100px){'
            ':root[data-theme="dshskin"] [data-maid-character="left"]{height:44%!important}'
            ':root[data-theme="dshskin"] [data-maid-character="vision"],'
            ':root[data-theme="dshskin"] [data-maid-character="right"]{height:40%!important}'
            "}\n"
        )
        if "--maid-navy-950" in css_text:
            # 深蓝侧栏 + 鎏金文字（对齐皮肤预览里的海军蓝侧栏）
            stage_css += (
                ':root[data-theme="dshskin"] .sidebar{background:linear-gradient(180deg,'
                "var(--maid-navy-950,#0a1229),var(--maid-navy-900,#10204d));"
                "border-right-color:#c5a46866}\n"
                ':root[data-theme="dshskin"] .sidebar .brand h1{color:var(--maid-gold-soft,#e2cfaa)}\n'
                ':root[data-theme="dshskin"] .sidebar .brand p,'
                ':root[data-theme="dshskin"] .sidebar .nav-label,'
                ':root[data-theme="dshskin"] .sidebar .side-foot'
                "{color:var(--maid-periwinkle,#8ea5da)}\n"
                ':root[data-theme="dshskin"] .sidebar .side-foot b{color:var(--maid-caption-ink,#d7def0)}\n'
                ':root[data-theme="dshskin"] .sidebar .brand .badge{background:#ffffff1f;'
                "color:var(--maid-gold-soft,#e2cfaa)}\n"
                ':root[data-theme="dshskin"] .sidebar .brand .badge.dbbadge{background:#ffffff14;'
                "color:var(--maid-periwinkle,#8ea5da)}\n"
                ':root[data-theme="dshskin"] .sidebar .nav button{color:var(--maid-caption-ink,#d7def0)}\n'
                ':root[data-theme="dshskin"] .sidebar .nav button:hover{background:#ffffff14}\n'
                ':root[data-theme="dshskin"] .sidebar .nav button.on{background:#c5a4682e;'
                "color:var(--maid-gold-soft,#e2cfaa)}\n"
                ':root[data-theme="dshskin"] .sidebar .nav .cnt{background:#ffffff1f;'
                "color:var(--maid-caption-ink,#d7def0)}\n"
                ':root[data-theme="dshskin"] .sidebar .side-foot{border-top-color:#ffffff14}\n'
            )
        if "--maid-glass" in css_text:
            # 内容卡玻璃化，让 palace 背景透出来（无玻璃变量的皮肤自动回退）
            stage_css += (
                ':root[data-theme="dshskin"] .card,:root[data-theme="dshskin"] .runcard,'
                ':root[data-theme="dshskin"] .sidebar .brand .badge'
                "{backdrop-filter:blur(8px)}\n"
                ':root[data-theme="dshskin"] .card{background:var(--maid-glass,var(--panel))}\n'
            )

    bridge = (
        f"/* skin-name: {meta.get('name') or 'DSH 皮肤'} */\n"
        f"/* skin-accent: {accent} */\n"
        + block(light, ':root[data-theme="dshskin"]', "light", dark=False)
        + block(darkv, ':root[data-theme="dshskin"][data-dark="1"]', "dark", dark=True)
        + touchup
    )
    # stage_css 必须放在原始 CSS 之后：原始规则里 character-stage 是
    # position:absolute;z-index:0，写前面会被后面的同名规则覆盖
    out = bridge + "\n" + css_text + "\n" + stage_css
    _SKIN_CACHE.update({"css": out, "at": now})
    return out
