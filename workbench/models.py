"""模型配置：本地 JSON 配置文件（data/model_config.json）。

模型台账（模型名 / 端点 / API Key / 默认模型）、门户「允许调用模型」总开关、
波次路由（规划 / 决策 / 检索 / 执行 / 总结 / 评审）统一持久化到本地配置文件
（默认 ``data/model_config.json``，可用 ``WORKBENCH_MODEL_CONFIG`` 覆盖）。
跟 IM 配置一个口径：方便查看、备份和手工修改；首次加载时若文件不存在，会自动
把旧库（``model_configs`` 表 + ``app_settings``）里的配置迁移过来，之后读写都以
本地文件为准。

设计原则：
- **环境变量仍然是兜底**：``.env`` 里配的 Key 会以只读条目 ``env`` 出现，
  不需要先配置就能用；想改就「另存为新模型」。
- **一个默认 + 多个备选**：``is_default`` 决定不指定模型时用哪条；
  每条都带 ``ready/why``，页面直接显示能不能用，不用猜。
- **Key 不出网**：对外只给掩码（``sk-****abcd``），明文只在内部调用时取；
  配置文件权限固定 600，写盘走临时文件 + 原子替换。

文件结构::

    {
      "models": {
        "deepseek": {"key": "deepseek", "name": "DeepSeek", "provider": "openai-compatible",
                     "base_url": "https://api.deepseek.com", "model": "deepseek-chat",
                     "api_key": "sk-...", "temperature": 0.2, "max_turns": 6,
                     "enabled": 1, "is_default": 1, "note": "",
                     "source": "manual", "updated_at": "2026-12-17T00:00:00+00:00"}
      },
      "waves": {"exec": "deepseek"},
      "llm_allowed": false
    }
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from workbench import dbio, localfile
from workbench.config import data_path
from workbench.db import connection, transaction

ENV_KEY = "env"
_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")
_PLACEHOLDERS = {"", "sk-xxx", "your-key", "changeme", "none", "null", "***"}

_SETTING_LLM = "portal.llm_enabled"
_SETTING_WAVES = "models.waves"

# 仅旧版数据库里才有的模型/开关表；现在只有 app_settings 还存其它功能设置
_SCHEMA_SETTINGS = """
CREATE TABLE IF NOT EXISTS app_settings(
  k          VARCHAR(80) PRIMARY KEY,
  v          TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_ready_gen = -1


def ensure_tables() -> None:
    """进程内只建一次 app_settings 表（其它功能设置仍存库，如规则种子标记）。"""
    global _ready_gen
    gen = dbio.generation()
    if _ready_gen == gen:
        return
    conn = connection()
    conn.executescript(_SCHEMA_SETTINGS)
    conn.commit()
    _ready_gen = gen


# ---------------------------------------------------------------------------
# 本地配置文件（路径 / 读写 / 缓存 / 旧库迁移）
# ---------------------------------------------------------------------------


def config_path() -> Path:
    """配置文件路径：WORKBENCH_MODEL_CONFIG 优先，否则 data/model_config.json。"""
    return data_path("WORKBENCH_MODEL_CONFIG", "model_config.json")


def path() -> str:
    return str(config_path())


def _defaults() -> dict[str, Any]:
    return {"models": {}, "waves": {}, "llm_allowed": False}


_LOCK = threading.RLock()
_CACHE: dict[str, Any] = {"path": "", "mtime": -1.0, "data": None}


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except Exception:
        return -1.0


def _normalize_model(key: str, raw: Any) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}

    def _float(value: Any, fallback: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return fallback

    def _int(value: Any, fallback: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return fallback

    return {
        "key": key,
        "name": str(src.get("name") or key).strip()[:60] or key,
        "provider": str(src.get("provider") or "openai-compatible").strip() or "openai-compatible",
        "base_url": str(src.get("base_url") or "").strip(),
        "model": str(src.get("model") or "").strip(),
        "api_key": str(src.get("api_key") or "").strip(),
        "temperature": _float(src.get("temperature"), 0.2),
        "max_turns": max(1, min(_int(src.get("max_turns"), 6), 30)),
        "enabled": 1 if src.get("enabled", 1) else 0,
        "is_default": 1 if src.get("is_default") else 0,
        "note": str(src.get("note") or "").strip()[:200],
        "source": str(src.get("source") or "manual"),
        "updated_at": str(src.get("updated_at") or ""),
    }


def _norm_waves(raw: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if k in WAVES and str(v or "").strip():
            out[k] = str(v).strip()
    # 旧版「测试」波次已并入「执行」：沿用原选择，避免升级后配置丢失。
    if "exec" not in out and str(raw.get("test") or "").strip():
        out["exec"] = str(raw["test"]).strip()
    return out


def _normalize(raw: Any) -> dict[str, Any]:
    data = _defaults()
    if not isinstance(raw, dict):
        return data
    models = raw.get("models")
    if isinstance(models, dict):
        for raw_key, item in models.items():
            key = str(raw_key or "").strip().lower()
            if key and key != ENV_KEY and _KEY_RE.fullmatch(key):
                data["models"][key] = _normalize_model(key, item)
    elif isinstance(models, list):
        for item in models:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip().lower()
            if key and key != ENV_KEY and _KEY_RE.fullmatch(key):
                data["models"][key] = _normalize_model(key, item)
    data["waves"] = _norm_waves(raw.get("waves"))
    data["llm_allowed"] = bool(raw.get("llm_allowed", False))
    return data


def _seed_from_db() -> dict[str, Any]:
    """首次加载（文件不存在）时，把旧库里的模型 / 波次 / 开关迁移过来。"""
    data = _defaults()
    try:
        conn = connection()
        try:
            rows = conn.execute("SELECT * FROM model_configs").fetchall()
        except Exception:
            rows = []
        for row in rows:
            d = dict(row)
            key = str(d.get("key") or "").strip().lower()
            if key and key != ENV_KEY and _KEY_RE.fullmatch(key):
                data["models"][key] = _normalize_model(key, d)
        try:
            srows = conn.execute(
                "SELECT k, v FROM app_settings WHERE k IN (?, ?)",
                (_SETTING_WAVES, _SETTING_LLM),
            ).fetchall()
        except Exception:
            srows = []
        for row in srows:
            k = str(row["k"])
            v = str(row["v"] if row["v"] is not None else "")
            if k == _SETTING_LLM:
                data["llm_allowed"] = v.strip() == "1"
            elif k == _SETTING_WAVES:
                try:
                    data["waves"] = _norm_waves(json.loads(v or "{}"))
                except (json.JSONDecodeError, TypeError):
                    pass
    except Exception:
        return data
    return data


def _read_file(p: Path) -> dict[str, Any]:
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        # 文件坏了：留一份备份再从旧库 / 默认值重建，避免直接覆盖丢内容
        try:
            shutil.copy(p, p.with_name(p.name + ".broken"))
        except Exception:
            pass
        return _seed_from_db()
    return _normalize(raw)


def _write(data: dict[str, Any]) -> None:
    p = config_path()
    localfile.write_json(p, data)
    with _LOCK:
        _CACHE.update({"path": str(p), "mtime": _mtime(p), "data": data})


def _load() -> dict[str, Any]:
    p = config_path()
    with _LOCK:
        if not p.exists():
            data = _seed_from_db()
            _write(data)
            return data
        mt = _mtime(p)
        if _CACHE["data"] is not None and _CACHE["path"] == str(p) and _CACHE["mtime"] == mt:
            return _CACHE["data"]
        data = _read_file(p)
        _CACHE.update({"path": str(p), "mtime": mt, "data": data})
        return data


def _mutate(fn) -> Any:
    with _LOCK:
        data = json.loads(json.dumps(_load(), ensure_ascii=False))
        result = fn(data)
        _write(data)
        return result


# ---------------------------------------------------------------------------
# 设置项：模型/波次/门户开关进本地文件；其它功能设置仍走库里的 app_settings
# ---------------------------------------------------------------------------


def get_setting(key: str, default: str = "") -> str:
    if key == _SETTING_LLM:
        return "1" if _load()["llm_allowed"] else "0"
    if key == _SETTING_WAVES:
        return json.dumps(_load()["waves"], ensure_ascii=False)
    ensure_tables()
    row = connection().execute("SELECT v FROM app_settings WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def set_setting(key: str, value: str) -> None:
    if key == _SETTING_LLM:
        on = str(value).strip() == "1"
        _mutate(lambda d: d.__setitem__("llm_allowed", on))
        return
    if key == _SETTING_WAVES:
        try:
            parsed = json.loads(value or "{}")
        except (json.JSONDecodeError, TypeError):
            parsed = {}
        waves = _norm_waves(parsed)
        _mutate(lambda d: d.__setitem__("waves", waves))
        return
    ensure_tables()
    with transaction() as conn:
        row = conn.execute("SELECT k FROM app_settings WHERE k=?", (key,)).fetchone()
        if row:
            conn.execute("UPDATE app_settings SET v=?, updated_at=? WHERE k=?", (value, _now(), key))
        else:
            conn.execute(
                "INSERT INTO app_settings(k,v,updated_at) VALUES(?,?,?)", (key, value, _now())
            )


def llm_allowed() -> bool:
    """门户级开关：人员 Agent 默认是否允许调用真实模型（默认关，避免误扣费）。"""
    return bool(_load()["llm_allowed"])


def set_llm_allowed(on: bool) -> None:
    _mutate(lambda d: d.__setitem__("llm_allowed", bool(on)))


# ---------------------------------------------------------------------------
# 波次路由：规划 / 决策 / 检索 / 执行 / 总结 / 评审 各阶段可指定模型，
# 留空则跟随默认模型（含主执行）。每次调用都重读配置，改完立即生效。
# ---------------------------------------------------------------------------

WAVES = ("plan", "decision", "search", "exec", "summary", "review")
WAVE_LABELS = {
    "plan": "规划", "decision": "决策", "search": "检索",
    "exec": "执行", "summary": "总结", "review": "评审",
}


def wave_map() -> dict[str, str]:
    return dict(_load()["waves"])


def set_wave(wave: str, key: str) -> None:
    """key 为空表示清除该波次的指定（回落到默认模型）。"""
    if wave not in WAVES:
        raise ValueError(f"未知波次 {wave}（可用：{'/'.join(WAVES)}）")
    if key and get_model(key) is None:
        raise ValueError(f"模型 {key} 不存在，请先 wb model add")

    def _apply(d: dict[str, Any]) -> None:
        waves = d.setdefault("waves", {})
        if key:
            waves[wave] = key
        else:
            waves.pop(wave, None)

    _mutate(_apply)


def resolve_wave(wave: str) -> dict[str, Any]:
    """波次生效模型：配置了就用配置 key，否则与 resolve() 同路回落默认。"""
    return resolve(wave_map().get(wave, ""))


# ---------------------------------------------------------------------------
# 环境变量兜底条目
# ---------------------------------------------------------------------------


def env_config() -> dict[str, Any]:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    return {
        "key": ENV_KEY,
        "name": ".env 默认（只读）",
        "provider": "openai-compatible",
        "base_url": os.getenv("OPENAI_BASE_URL", "").strip(),
        "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
        "api_key": key,
        "temperature": 0.2,
        "max_turns": int(os.getenv("WORKBENCH_RUN_TURNS", "6") or 6),
        "enabled": 1,
        "is_default": 0,
        "note": "来自 .env：WORKBENCH_LLM / OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL",
        "source": "env",
        "updated_at": "",
    }


def _mask(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return f"{key[:3]}****{key[-4:]}"


def _why(cfg: dict[str, Any]) -> str:
    if not cfg.get("enabled", 1):
        return "已停用"
    key = (cfg.get("api_key") or "").strip()
    if key.lower() in _PLACEHOLDERS or len(key) < 20:
        return "未配置可用的 API Key（至少 20 位，且不能是占位符）"
    if not (cfg.get("model") or "").strip():
        return "未填写模型名"
    return ""


def _decorate(cfg: dict[str, Any], mask: bool = True) -> dict[str, Any]:
    out = dict(cfg)
    out["ready"] = not _why(cfg)
    out["why"] = _why(cfg)
    out["editable"] = out.get("source") != "env"
    out["api_key_masked"] = _mask(out.get("api_key", ""))
    if mask:
        out["has_key"] = bool(out.get("api_key"))
        out.pop("api_key", None)
    return out


# ---------------------------------------------------------------------------
# 模型读写（本地配置文件）
# ---------------------------------------------------------------------------


def list_models(mask: bool = True) -> list[dict[str, Any]]:
    """配置文件里的模型 + .env 兜底条目（已配置同 key 时不重复展示）。"""
    models = _load()["models"]
    rows = sorted(models.values(), key=lambda m: (-int(m.get("is_default") or 0), m["key"]))
    out: list[dict[str, Any]] = []
    if ENV_KEY not in models:
        env = env_config()
        if (env["api_key"] or "").strip():
            out.append(_decorate(env, mask))
    return out + [_decorate(dict(r), mask) for r in rows]


def get_model(key: str) -> dict[str, Any] | None:
    """取明文配置（内部调用用，不要直接返回给前端）。"""
    if not key:
        return None
    if key == ENV_KEY:
        env = env_config()
        return env if (env["api_key"] or "").strip() else None
    item = _load()["models"].get(key)
    return dict(item) if item else None


def default_model() -> dict[str, Any] | None:
    models = _load()["models"]
    for key in sorted(models):
        item = models[key]
        if item.get("is_default") and item.get("enabled"):
            return dict(item)
    env = env_config()
    return env if (env["api_key"] or "").strip() else None


def resolve(key: str = "") -> dict[str, Any]:
    """最终生效的模型：显式 key → 默认模型 → .env。始终返回带 ready/why 的字典。"""
    cfg = get_model(key) if key else None
    if cfg is None:
        cfg = default_model()
    if cfg is None:
        cfg = env_config()
        cfg["is_default"] = 0
    out = _decorate(cfg, mask=False)
    out["resolved_from"] = "explicit" if key and cfg.get("key") == key else (
        "default" if cfg.get("is_default") else ("env" if cfg.get("source") == "env" else "fallback")
    )
    return out


def upsert_model(payload: dict[str, Any]) -> dict[str, Any]:
    key = (payload.get("key") or "").strip().lower()
    if not _KEY_RE.fullmatch(key):
        raise ValueError(
            f"模型标识「{key or '空'}」不合规：须以小写字母开头，2–24 位小写字母、数字、下划线或短横线"
        )
    if key == ENV_KEY:
        raise ValueError("env 是 .env 兜底条目的保留标识，请换一个标识")
    name = (payload.get("name") or key).strip()[:60]
    model = (payload.get("model") or "").strip()
    if not model:
        raise ValueError("模型名不能为空（例如 deepseek-chat、gpt-4o-mini）")

    existing = get_model(key)
    raw_key = (payload.get("api_key") or "").strip()
    if raw_key in _PLACEHOLDERS and existing:
        raw_key = existing.get("api_key", "")  # 前端回填空/掩码 → 保留原 Key
    base_url = (payload.get("base_url") or "").strip()
    try:
        temperature = float(payload.get("temperature", 0.2))
    except (TypeError, ValueError):
        temperature = 0.2
    try:
        max_turns = int(payload.get("max_turns", 6))
    except (TypeError, ValueError):
        max_turns = 6
    max_turns = max(1, min(max_turns, 30))
    enabled = 1 if payload.get("enabled", True) else 0
    make_default = bool(payload.get("is_default"))
    prev_default = int((existing or {}).get("is_default", 0) or 0)
    is_default = 1 if make_default else int(payload.get("is_default", prev_default) or 0)

    item = _normalize_model(key, {
        "name": name,
        "provider": (payload.get("provider") or "openai-compatible").strip() or "openai-compatible",
        "base_url": base_url,
        "model": model,
        "api_key": raw_key,
        "temperature": temperature,
        "max_turns": max_turns,
        "enabled": enabled,
        "is_default": is_default,
        "note": (payload.get("note") or "").strip()[:200],
        "source": "manual",
        "updated_at": _now(),
    })

    def _apply(d: dict[str, Any]) -> None:
        if make_default:
            for other in d["models"].values():
                other["is_default"] = 0
        d["models"][key] = item

    _mutate(_apply)
    return _decorate(get_model(key) or {}, mask=True)


def delete_model(key: str) -> dict[str, Any]:
    if key == ENV_KEY:
        raise ValueError("env 是 .env 兜底条目，删不掉；要停用请关掉 .env 里的 Key")
    if get_model(key) is None:
        raise KeyError(f"模型 {key} 不存在")

    def _apply(d: dict[str, Any]) -> None:
        d["models"].pop(key, None)
        # 波次里指向已删模型的引用一并清掉（否则页面会显示不可用的旧标识）
        waves = d.get("waves") or {}
        for wave in [w for w, k in waves.items() if k == key]:
            waves.pop(wave, None)

    _mutate(_apply)
    # 解除人员绑定，避免留下悬空引用（人员档案仍在库里）
    try:
        with transaction() as conn:
            conn.execute("UPDATE people SET model_key='' WHERE model_key=?", (key,))
    except Exception:
        pass
    return {"ok": True, "key": key}


def set_default(key: str) -> dict[str, Any]:
    if get_model(key) is None:
        raise KeyError(f"模型 {key} 不存在")

    def _apply(d: dict[str, Any]) -> None:
        for item in d["models"].values():
            item["is_default"] = 0
        if key != ENV_KEY:
            d["models"][key]["is_default"] = 1

    _mutate(_apply)
    return {"ok": True, "default": key}


def probe(key: str) -> dict[str, Any]:
    """发一次极小的补全请求验证连通性（会产生极少量费用）。"""
    cfg = resolve(key)
    if not cfg["ready"]:
        return {"ok": False, "error": cfg["why"], "model": cfg.get("model", "")}
    try:
        import httpx
        from openharness.api.openai_client import _normalize_openai_base_url

        base = _normalize_openai_base_url(cfg.get("base_url") or None) or "https://api.openai.com/v1"
        url = base.rstrip("/") + "/chat/completions"
        resp = httpx.post(
            url,
            headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
            json={
                "model": cfg["model"],
                "messages": [{"role": "user", "content": "回复 ok"}],
                "max_tokens": 8,
                "stream": False,
            },
            timeout=25.0,
        )
        if resp.status_code >= 400:
            text = resp.text[:300]
            return {"ok": False, "model": cfg["model"], "status": resp.status_code,
                    "error": f"HTTP {resp.status_code}：{text}"}
        data = resp.json()
        content = (
            (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        ).strip()
        usage = data.get("usage") or {}
        return {
            "ok": True, "model": cfg["model"], "reply": content[:80],
            "usage": {"prompt": usage.get("prompt_tokens", 0), "completion": usage.get("completion_tokens", 0)},
            "endpoint": url,
        }
    except Exception as exc:  # 网络/依赖问题都要如实回传，不能吞
        return {"ok": False, "model": cfg.get("model", ""), "error": f"{type(exc).__name__}: {exc}"}


def summary() -> dict[str, Any]:
    items = list_models()
    return {
        "count": len(items),
        "ready": len([m for m in items if m["ready"]]),
        "default": next((m["key"] for m in items if m.get("is_default")), ENV_KEY),
        "llm_allowed": llm_allowed(),
    }
