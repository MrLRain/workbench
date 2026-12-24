"""DSH（DeepSeek Harness）插件中心目录接入。

定位：这里只读 Registry、生成官方安装命令，**不执行任何第三方代码**。
DSH 插件是 JS/TS 生态，无法直接跑在 Python 工作台里；工作台把它当作
「工具箱目录」：浏览 / 搜索 / 复制命令 / 回 DSH 安装 / 回来刷新状态。

Registry 格式参考 YELEBAI/dsh-plugin-marketplace 的 v2：
    {"schemaVersion":2, "generatedAt":"...", "plugins":[...]}
每个条目的 install.spec 必须是精确 npm 版本或带 40 位 commit 的 github spec，
才允许生成一键安装命令；其余条目只给说明链接。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_REGISTRY = (
    "https://raw.githubusercontent.com/YELEBAI/dsh-plugin-marketplace/"
    "main/registry/plugins.json"
)
CACHE_SECONDS = 900
REQUEST_TIMEOUT = 12
# Registry 会随插件增长（2026-12 已到 ~25MB）。默认留足余量，且可由
# WORKBENCH_DSH_MAX_BYTES 调整；真正超限时要显式报错并回退，绝不解析半截 JSON。
MAX_BYTES = 64 * 1024 * 1024
MAX_BYTES_MIN = 1024 * 1024
MAX_BYTES_CAP = 1024 * 1024 * 1024

_NPM_SPEC = re.compile(r"^(?:@[a-z0-9._-]+/)?[a-z0-9][a-z0-9._-]*@\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_GH_SPEC = re.compile(r"^github:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9a-f]{40}$")
_PROFILE = re.compile(r"^[a-z][a-z0-9-]{0,20}$")

_SNAPSHOT = Path(__file__).with_name("dsh_snapshot.json")
_lock = threading.Lock()
_cache: list[dict[str, Any]] = []
_cache_at = 0.0
_cache_source = ""


def registry_url() -> str:
    return (
        os.environ.get("WORKBENCH_DSH_REGISTRY_URL", "").strip()
        or os.environ.get("DSH_PLUGIN_REGISTRY_URL", "").strip()
        or DEFAULT_REGISTRY
    )


def _max_bytes() -> int:
    raw = os.environ.get("WORKBENCH_DSH_MAX_BYTES", "").strip()
    try:
        value = int(raw) if raw else MAX_BYTES
    except ValueError:
        value = MAX_BYTES
    return max(MAX_BYTES_MIN, min(value, MAX_BYTES_CAP))


def _read(url: str) -> str:
    """完整读取 Registry。

    注意两点历史坑：
    1. 早期按 8MB 截断，Registry 涨到 25MB 后必然 JSONDecodeError；
    2. HTTPResponse.read(n) 在分块传输下可能不足 n 字节就返回，
       必须循环读满，否则会在任意位置截断。
    """
    if not url.startswith("https://"):
        raise ValueError("Registry 只接受 HTTPS 地址")
    limit = _max_bytes()
    req = urllib.request.Request(url, headers={
        "User-Agent": "workbench-dsh-catalog/1.0",
        "Accept-Encoding": "identity",  # 避免压缩流下 read(n) 语义歧义
    })
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        chunks: list[bytes] = []
        total = 0
        while total < limit:
            chunk = resp.read(min(256 * 1024, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total >= limit and resp.read(1):
            raise ValueError(
                f"Registry 超过 {limit // (1024 * 1024)} MB 上限（WORKBENCH_DSH_MAX_BYTES 可调），"
                "已停止读取以免占用过多内存"
            )
    raw = b"".join(chunks)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Registry 不是合法 UTF-8（字节偏移 {exc.start}）") from exc


def _load_snapshot() -> list[dict[str, Any]]:
    try:
        data = json.loads(_SNAPSHOT.read_text(encoding="utf-8"))
        return list(data.get("plugins") or [])
    except Exception:
        return []


def _command(spec: str, install: dict[str, Any], profile: str) -> str:
    if str(install.get("mode") or "") != "automatic":
        return ""
    if str(install.get("source") or "") == "npm" and _NPM_SPEC.match(spec):
        return f"dsh plugin --profile {profile} add {spec}"
    if str(install.get("source") or "") == "github" and _GH_SPEC.match(spec):
        return f"dsh plugin --profile {profile} add {spec}"
    return ""


def _normalize(raw: Any, profile: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    owner = str(raw.get("owner") or "")
    repo = str(raw.get("repo") or "")
    full = str(raw.get("fullName") or (f"{owner}/{repo}" if owner and repo else ""))
    if not full:
        return None
    install = raw.get("install") if isinstance(raw.get("install"), dict) else {}
    spec = str(install.get("spec") or "")
    profiles = [str(p) for p in (install.get("profiles") or []) if p]
    usable = profile in profiles if profiles else True
    topics = [str(t) for t in (raw.get("topics") or [])[:8] if t]
    return {
        "id": full,
        "name": repo or full.split("/")[-1],
        "full_name": full,
        "description": str(raw.get("description") or "")[:400],
        "owner": owner,
        "repo_url": str(raw.get("htmlUrl") or f"https://github.com/{full}"),
        "stars": int(raw.get("stars") or 0),
        "forks": int(raw.get("forks") or 0),
        "language": str(raw.get("language") or ""),
        "license": str(raw.get("license") or ""),
        "updated_at": str(raw.get("updatedAt") or ""),
        "verified_at": str(raw.get("verifiedAt") or ""),
        "verified_commit": str(raw.get("verifiedCommit") or ""),
        "package_name": str(raw.get("packageName") or ""),
        "version": str(raw.get("version") or ""),
        "topics": topics,
        "install_mode": str(install.get("mode") or ""),
        "source": str(install.get("source") or ""),
        "profiles": profiles,
        "requires_restart": bool(install.get("requiresRestart")),
        "instructions_url": str(install.get("instructionsUrl") or ""),
        "command": _command(spec, install, profile) if usable else "",
    }


def _valid_profile(profile: str) -> str:
    value = str(profile or "web").strip().lower()
    if not _PROFILE.match(value):
        raise ValueError("profile 只能是小写字母、数字和连字符")
    return value


def load(refresh: bool = False, profile: str = "web") -> dict[str, Any]:
    """返回规范化后的目录；网络失败时用最近一次有效值或内置快照。"""
    global _cache, _cache_at, _cache_source
    profile = _valid_profile(profile)
    now = time.time()
    with _lock:
        if not refresh and _cache and now - _cache_at < CACHE_SECONDS:
            return _normalize_all(_cache, profile, _cache_source, now)
        raw_plugins: list[Any] = []
        source = "snapshot"
        error = ""
        try:
            text = _read(registry_url())
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Registry JSON 不完整（第 {exc.lineno} 行 / 偏移 {exc.pos}），"
                    "已回退最近一次有效目录"
                ) from exc
            if not isinstance(data, dict):
                raise ValueError("Registry 根节点不是对象")
            if int(data.get("schemaVersion") or 0) < 2:
                raise ValueError("Registry schemaVersion 不是 v2")
            raw_plugins = list(data.get("plugins") or [])
            if not raw_plugins:
                raise ValueError("Registry 目录为空")
            source = "registry"
        except Exception as exc:
            # 网络 / 解析失败都不允许把异常抛给页面：降级到缓存或内置快照。
            error = f"{type(exc).__name__}: {exc}"
            raw_plugins = _cache or _load_snapshot()
        if not raw_plugins:
            return {"plugins": [], "source": "empty", "error": error,
                    "registry": registry_url(), "generated_at": "", "total": 0}
        _cache = raw_plugins
        _cache_at = now
        _cache_source = source
        return _normalize_all(raw_plugins, profile, source, now, error)


def _normalize_all(
    raw_plugins: list[Any], profile: str, source: str, now: float, error: str = ""
) -> dict[str, Any]:
    items = [x for x in (_normalize(p, profile) for p in raw_plugins) if x]
    return {
        "plugins": items,
        "source": source,
        "error": error,
        "registry": registry_url(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
        "total": len(items),
    }


def catalog(q: str = "", sort: str = "stars", limit: int = 100, refresh: bool = False,
            profile: str = "web") -> dict[str, Any]:
    data = load(refresh=refresh, profile=profile)
    items = data["plugins"]
    needle = (q or "").strip().lower()
    if needle:
        items = [
            p for p in items
            if needle in " ".join([
                p["full_name"], p["description"], p["package_name"], *p["topics"]
            ]).lower()
        ]
    if sort == "name":
        items.sort(key=lambda p: p["name"].lower())
    elif sort == "updated":
        items.sort(key=lambda p: p["updated_at"], reverse=True)
    else:
        items.sort(key=lambda p: (p["stars"], p["updated_at"]), reverse=True)
    size = max(1, min(int(limit or 100), 200))
    return {**data, "plugins": items[:size], "matched": len(items)}


def command_for(plugin_id: str, profile: str = "web") -> dict[str, Any]:
    profile = _valid_profile(profile)
    data = load(profile=profile)
    target = next((p for p in data["plugins"] if p["id"].lower() == str(plugin_id).lower()), None)
    if target is None:
        raise KeyError(plugin_id)
    if target["command"]:
        return {
            "plugin": target["id"], "profile": profile, "command": target["command"],
            "ok": True, "reason": "", "instructions_url": target["instructions_url"],
        }
    reason = (
        "该 profile 不在插件声明的支持列表中" if profile not in target["profiles"] and target["profiles"]
        else "Registry 未验证精确版本/commit，或安装需要引导授权"
    )
    return {
        "plugin": target["id"], "profile": profile, "command": "", "ok": False,
        "reason": reason, "instructions_url": target["instructions_url"],
    }


def status() -> dict[str, Any]:
    with _lock:
        age = max(0, int(time.time() - _cache_at)) if _cache else -1
        cached = len(_cache)
    return {
        "dsh_cli": bool(shutil.which("dsh")),
        "node": bool(shutil.which("node")),
        "npx": bool(shutil.which("npx")),
        "registry": registry_url(),
        "max_bytes": _max_bytes(),
        "cached": cached,
        "cache_age_seconds": age,
        "cache_source": _cache_source,
        "install_hint": (
            "dsh CLI 未找到：先安装 DeepSeek Harness，或在 ~/.workbuddy 环境里执行 npx -y @deepseek-ai/dsh"
        ),
    }
