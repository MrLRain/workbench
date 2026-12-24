"""材料摄取层：把「业务需求 + 代码空间 + 数据库」变成一份统一事实清单。

三份输入都是可替换的：
- 业务需求：``materials/business.md``（或 WORKBENCH_BUSINESS_FILE）
- 代码空间：``WORKBENCH_CODE_ROOT``，扫描真实页面路由与已注册工具
- 数据库：内置 workbench.db + 可选 WORKBENCH_EXTERNAL_DB_URL

产出的 ``facts`` 是人员 / 角色分析器唯一的输入，避免「每个人能做什么」
靠拍脑袋写死：能力项必须与代码里真实存在的页面、工具、表取交集。
"""

from __future__ import annotations

import copy
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from workbench import codebase
from workbench.config import PACKAGE_ROOT, PROJECT_ROOT, settings
from workbench.db import connection, external_db

MATERIALS_DIR = Path(
    os.getenv("WORKBENCH_MATERIALS_DIR", str(PROJECT_ROOT / "materials"))
).resolve()
BUSINESS_FILE = Path(
    os.getenv("WORKBENCH_BUSINESS_FILE", str(MATERIALS_DIR / "business.md"))
).resolve()

_SECTIONS = {
    "goals": re.compile(r"目标|背景|概述|简介"),
    "pages": re.compile(r"页面|视图|菜单"),
    "roles": re.compile(r"角色|岗位|权限"),
    "people": re.compile(r"人员|成员|组织|团队"),
    "glossary": re.compile(r"术语|说明|约定"),
}

# 独立页面（不挂在 SPA 的 data-view 上）
STANDALONE_PAGES = {"print": "/print", "people": "/people"}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parts(line: str) -> list[str]:
    return [p.strip() for p in line.lstrip(" \t-*").split("|")]


def _list(raw: str) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


def _sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {k: [] for k in _SECTIONS}
    title = ""
    current = ""
    for line in text.splitlines():
        if line.startswith("# ") and not title:
            title = line[2:].strip()
        if line.startswith("## "):
            heading = line[3:].strip()
            current = next((k for k, pat in _SECTIONS.items() if pat.search(heading)), "")
            continue
        if current and re.match(r"^\s*[-*]\s+", line):
            out[current].append(line.strip())
    out["_title"] = [title]  # type: ignore[assignment]
    return out


def _parse_pages(lines: list[str]) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    for line in lines:
        parts = _parts(line)
        if len(parts) < 2 or not re.fullmatch(r"[a-z][a-z0-9_]*", parts[0]):
            continue
        key = parts[0]
        pages.append(
            {
                "key": key,
                "label": parts[1],
                "description": parts[2] if len(parts) > 2 else "",
                "ops": _list(parts[3]) if len(parts) > 3 else ["read"],
                "url": STANDALONE_PAGES.get(key, f"/?view={key}"),
            }
        )
    return pages


def _parse_roles(lines: list[str]) -> list[dict[str, Any]]:
    roles: list[dict[str, Any]] = []
    for line in lines:
        parts = _parts(line)
        if len(parts) < 2:
            continue
        kv: dict[str, str] = {}
        prose: list[str] = []
        for chunk in parts[2:]:
            m = re.match(r"^([a-z_]+)\s*=\s*(.+)$", chunk)
            if m:
                kv[m.group(1)] = m.group(2).strip()
            elif chunk:
                prose.append(chunk)
        roles.append(
            {
                "key": parts[0],
                "name": parts[1],
                "pages": _list(kv.get("pages", "*")) or ["*"],
                "tools": _list(kv.get("tools", "*")) or ["*"],
                "ops": _list(kv.get("ops", "read")) or ["read"],
                "scope": kv.get("scope", "own"),
                "description": "；".join(prose),
            }
        )
    return roles


def _parse_people(lines: list[str]) -> list[dict[str, Any]]:
    people: list[dict[str, Any]] = []
    for line in lines:
        parts = _parts(line)
        if not parts or not parts[0]:
            continue
        people.append(
            {
                "name": parts[0],
                "role": parts[1] if len(parts) > 1 else "viewer",
                "department": parts[2] if len(parts) > 2 else "",
                "duty": parts[3] if len(parts) > 3 else "",
            }
        )
    return people


def parse_business() -> dict[str, Any]:
    if not BUSINESS_FILE.is_file():
        return {
            "ok": False,
            "path": str(BUSINESS_FILE),
            "title": "",
            "goals": [],
            "pages": [],
            "roles": [],
            "people": [],
            "glossary": [],
        }
    text = BUSINESS_FILE.read_text(encoding="utf-8")
    sec = _sections(text)
    return {
        "ok": True,
        "path": str(BUSINESS_FILE),
        "title": sec["_title"][0] if sec.get("_title") else BUSINESS_FILE.name,
        "goals": [_parts(x)[0] for x in sec["goals"] if _parts(x)],
        "pages": _parse_pages(sec["pages"]),
        "roles": _parse_roles(sec["roles"]),
        "people": _parse_people(sec["people"]),
        "glossary": [_parts(x)[0] for x in sec["glossary"] if _parts(x)],
    }


def collect_code() -> dict[str, Any]:
    from workbench.tools import runtime

    status = codebase.status()
    outline = codebase.outline()
    routes: list[str] = []
    web_py = PACKAGE_ROOT / "web.py"
    if web_py.is_file():
        source = web_py.read_text(encoding="utf-8")
        routes = sorted(set(re.findall(r'@app\.get\("(/[^"{]+)"', source)))
    views: list[str] = []
    index_html = PACKAGE_ROOT / "static" / "index.html"
    if index_html.is_file():
        views = sorted(set(re.findall(r'data-view="([\w-]+)"', index_html.read_text(encoding="utf-8"))))
    tools = [
        {
            "name": t["name"],
            "description": t["description"],
            "capability": t.get("capability", "read"),
        }
        for t in runtime.catalog()
    ]
    return {
        "root": str(settings.code_root),
        "files": status.get("files", 0),
        "chunks": status.get("chunks", 0),
        "indexed_at": status.get("indexed_at", ""),
        "embedding_provider": status.get("provider", "local"),
        "by_ext": outline.get("by_ext", {}),
        "by_dir": outline.get("by_dir", {}),
        "views": views,
        "routes": routes,
        "pages": [r for r in routes if not r.startswith("/api/") and not r.startswith("/static")],
        "tools": tools,
    }


def collect_database() -> dict[str, Any]:
    conn = connection()
    names = conn.tables()
    infos = conn.table_info_many(names)
    counts = conn.count_rows_many(names)
    tables: list[dict[str, Any]] = [
        {
            "name": name,
            "columns": [c["name"] for c in infos.get(name, [])],
            "rows": counts.get(name, 0),
        }
        for name in names
    ]

    people: list[dict[str, Any]] = []
    tags: dict[str, int] = {}
    try:
        people = [
            dict(r)
            for r in conn.execute(
                "SELECT assignee AS name, COUNT(*) AS total, "
                "SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done, "
                "SUM(CASE WHEN status IN ('todo','doing') THEN 1 ELSE 0 END) AS open, "
                "MAX(updated_at) AS last_active "
                "FROM tasks WHERE TRIM(COALESCE(assignee,''))<>'' "
                "GROUP BY assignee ORDER BY total DESC, name"
            )
        ]
    except Exception:  # 表还没建好时不影响其余材料
        pass
    ext: dict[str, Any] = {
        "configured": external_db.configured,
        "backend": external_db.backend,
        "url": settings.external_db_url,
        "tables": [],
    }
    if external_db.configured:
        try:
            ext["tables"] = external_db.tables()
        except Exception as exc:  # 外部库不可达不应拖垮材料摄取
            ext["error"] = f"{type(exc).__name__}: {exc}"
    return {
        "builtin_db": str(settings.db_path),
        "tables": tables,
        "people": people,
        "task_tags": tags,
        "external": ext,
    }


def match(patterns: list[str], value: str) -> bool:
    """支持 ``*`` 与 ``code_*`` 这类前缀通配。"""
    for pat in patterns:
        if pat == "*" or pat == value:
            return True
        if "*" in pat:
            import fnmatch

            if fnmatch.fnmatch(value, pat):
                return True
    return False


def aliases(pages: list[dict[str, Any]]) -> dict[str, str]:
    """中文页面名 / 常见同义词 → 页面 key，供 Agent 理解「打开统计页」。"""
    extra = {
        "待办": "todo", "待办页": "todo", "任务列表": "todo", "任务页": "todo",
        "进行中": "doing", "已完成": "done", "完成页": "done",
        "汇总": "summary", "汇总页": "summary", "周报": "summary", "总结": "summary",
        "统计": "stats", "统计页": "stats", "报表": "stats", "图表": "stats", "看板": "stats",
        "代码": "code", "代码空间": "code", "源码": "code",
        "数据库": "database", "数据页": "database",
        "审计": "audit", "日志": "audit", "操作审计": "audit",
        "打印": "print", "打印页": "print", "排版": "print",
        "人员": "people", "人员页": "people", "门户": "people",
    }
    for page in pages:
        extra[page["label"]] = page["key"]
        extra[page["key"]] = page["key"]
        extra[page["key"].lower()] = page["key"]
    return extra


_COLLECT_TTL = 20.0  # 新鲜期：这段时间内直接命中
_COLLECT_STALE = 300.0  # 过期但还愿意用旧值的上限；超出才同步重算
_collect_cache: "tuple[float, dict[str, Any]] | None" = None
_collect_lock = threading.Lock()
_collect_refreshing = False


def collect(force: bool = False) -> dict[str, Any]:
    """对外主入口：三份材料 → 交叉校验后的事实清单。

    一次收集要读表结构、统计行数、聚合代码索引，远程 MySQL 上 0.5~3 秒，
    而门户打开一屏会调它好几次。所以做了两级：新鲜期直接命中；过了新鲜期
    但还不到 5 分钟时先返回旧值、后台刷新，页面不会被材料采集拖住。
    """
    global _collect_cache, _collect_refreshing
    now = time.monotonic()
    cached = _collect_cache
    if not force and cached is not None:
        age = now - cached[0]
        if age < _COLLECT_TTL:
            return copy.deepcopy(cached[1])
        if age < _COLLECT_STALE:
            if not _collect_refreshing:
                with _collect_lock:
                    if not _collect_refreshing:
                        _collect_refreshing = True
                        threading.Thread(
                            target=_refresh, name="materials-refresh", daemon=True
                        ).start()
            return copy.deepcopy(cached[1])
    facts = _collect()
    with _collect_lock:
        _collect_cache = (time.monotonic(), facts)
    return copy.deepcopy(facts)


def _refresh() -> None:
    """后台重算，失败就继续用旧值（材料采集不该让请求报错）。"""
    global _collect_cache, _collect_refreshing
    try:
        facts = _collect()
        with _collect_lock:
            _collect_cache = (time.monotonic(), facts)
    except Exception:
        pass
    finally:
        _collect_refreshing = False


def invalidate() -> None:
    """材料变了（切代码空间 / 重建索引）时立刻失效缓存。"""
    global _collect_cache
    _collect_cache = None


def _collect() -> dict[str, Any]:
    """真正干活的那份：三份材料 → 交叉校验后的事实清单。"""
    business = parse_business()
    code = collect_code()
    database = collect_database()
    warnings: list[str] = []
    if not business["ok"]:
        warnings.append(f"业务需求文档不存在：{BUSINESS_FILE}")
    if not business["roles"]:
        warnings.append("业务需求里没有解析到角色定义，将使用内置最小角色集")
    if code["files"] == 0:
        warnings.append("代码空间尚未索引，建议先执行 wb.cmd index")

    known_views = set(code["views"])
    known_pages = set(code["pages"])
    tool_names = {t["name"] for t in code["tools"]}
    page_defs = business["pages"]
    if not page_defs and code["views"]:
        # 没有业务需求文档时，先用代码里真实存在的视图兜底，
        # 保证门户能新增人员、能算能力矩阵（页面名称先用 key 代替）。
        page_defs = [
            {"key": v, "label": v, "description": "代码里扫描到的视图",
             "ops": ["read"], "url": f"/?view={v}"}
            for v in code["views"]
        ] + [
            {"key": k, "label": k, "description": "独立页面", "ops": ["read"], "url": u}
            for k, u in STANDALONE_PAGES.items()
        ]
        warnings.append(
            "未解析到业务需求里的页面定义，页面清单暂用代码扫描结果；"
            "角色边界要用 materials/business.md 才能精确下来"
        )
    pages: list[dict[str, Any]] = []
    for page in page_defs:
        key = page["key"]
        available = (
            key in known_views
            or page["url"] in known_pages
            or key in STANDALONE_PAGES
        )
        pages.append(
            {
                **page,
                "available": bool(available),
                "source": "业务需求 + 代码路由" if available else "业务需求（代码里未找到）",
            }
        )
        if not available:
            warnings.append(f"页面 {key} 只在需求里出现，代码里没有对应路由")

    for role in business["roles"]:
        resolved = [t for t in role["tools"] if t == "*" or "*" not in t]
        # 工具白名单与真实注册工具取交集
        role["resolved_tools"] = sorted(
            {name for name in tool_names if match(role["tools"], name)}
        )
        role["resolved_pages"] = sorted(
            {p["key"] for p in pages if match(role["pages"], p["key"]) and p["available"]}
        )
        role["declared_tools"] = resolved

    doc_people = {p["name"] for p in business["people"]}
    db_people = {p["name"] for p in database["people"]}
    return {
        "generated_at": _utcnow(),
        "sources": [
            {
                "type": "业务需求",
                "path": str(BUSINESS_FILE),
                "ok": business["ok"],
                "detail": business["title"] or "未找到文档",
            },
            {
                "type": "代码空间",
                "path": code["root"],
                "ok": code["files"] > 0,
                "detail": f"{code['files']} 文件 / {code['chunks']} 片段 / {len(code['tools'])} 工具",
            },
            {
                "type": "数据库",
                "path": database["builtin_db"],
                "ok": bool(database["tables"]),
                "detail": f"{len(database['tables'])} 张表 / {len(db_people)} 位负责人"
                + (f" / 外部库 {database['external']['backend']}" if database["external"]["configured"] else ""),
            },
        ],
        "business": {
            **{k: business[k] for k in ("ok", "path", "title", "goals", "roles", "people", "glossary")},
        },
        "pages": pages,
        "page_aliases": aliases(pages),
        "code": code,
        "database": database,
        "people_union": sorted(doc_people | db_people),
        "summary": {
            "pages": len([p for p in pages if p["available"]]),
            "roles": len(business["roles"]),
            "tools": len(tool_names),
            "tables": len(database["tables"]),
            "people_from_doc": len(doc_people),
            "people_from_db": len(db_people),
            "people_union": len(doc_people | db_people),
        },
        "warnings": warnings,
    }
