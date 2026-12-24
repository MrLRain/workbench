"""IM 配置持久化：飞书 / 企业微信 / 微信(公众号) / 个人微信(iLink) 统一落到配置文件。

之前这些配置存在数据库 ``app_settings`` 表里；现在改为本地 JSON 配置文件
（默认 ``data/im_config.json``，可用 ``WORKBENCH_IM_CONFIG`` 覆盖），方便查看、
备份和手工修改。首次加载时若文件不存在，会自动把库里已有配置迁移过来，之后
读写都以文件为准。

文件结构（凭证为明文，文件权限固定 600，接口只回掩码）::

    {
      "platforms": {
        "feishu": {"enabled": false, "token": "", "secret": "", "webhook": "",
                    "app_id": "", "app_secret": ""},
        "wecom":  { ... },
        "wechat": { ... }
      },
      "ilink": {"enabled": false, "bot_token": "", "bot_id": "", "user_id": "",
                "baseurl": "", "cursor": "", "dispatch_task": true,
                "dispatch_discussion": true, "push_user_id": "", "push_context": ""},
      "reply": {
        "feishu": {"enabled": true, "mode": "all", "default_reply": "",
                   "liaison": {"id": "p9d5ed678fe", "name": "B"},
                   "persons": [{"id": "ou_xxx", "name": "张三", "mode": "custom", "reply": "..."}]},
        "wecom": { ... }, "wechat": { ... }, "ilink": { ... }
      },
      "dispatch": {
        "events": {"task": {"wechat": true, "feishu": true},
                   "review": {"wechat": true, "feishu": true},
                   "discussion": {"wechat": true, "feishu": true},
                   "run": {"wechat": true, "feishu": true}},
        "auto_review": true
      }
    }

统一分发（``dispatch``）：事件 × 通道矩阵 + 自动验收开关：
- ``events``：四类事件（task 任务变更 / review 验收进展 / discussion 讨论进展 / run 执行完成）
  × 双通道（wechat 个人微信 / feishu 飞书）。一处事件发生，所有开启的通道同时触达；
  各通道独立失败互不影响。
- ``auto_review``：执行完成后任务自动 doing → review（待验收），走产品验收流收口。

回复规则（``reply``）按平台独立配置：
- ``enabled``：总开关，关掉后该平台收到消息一律不回。
- ``mode``：``all`` 所有人回复（个人规则可覆盖）/ ``whitelist`` 仅回复 persons 里的人 / ``off`` 都不回。
- ``persons``：个人规则，``id`` 为用户标识（飞书 open_id、微信 FromUserName / from_user_id），
  ``mode`` 为 ``agent``（交给工作台 Agent 回复）/ ``custom``（固定回复 ``reply``）/ ``ignore``（不回复）。
- ``liaison``：联络员 / 回复人（工作台人员 id + 姓名）。设置后该平台收到的消息由这位
  人员的 Agent 回复（带 TA 的人设、权限与模型），不设置则走工作台默认 Agent。
- ``default_reply``：Agent 没有产出回复或处理失败时的兜底回复，保证聊天一定有人应答。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from workbench.config import data_path

PLATFORMS = ("wecom", "wechat", "feishu")
REPLY_PLATFORMS = ("feishu", "wecom", "wechat", "ilink")
REPLY_MODES = ("all", "whitelist", "off")
PERSON_MODES = ("agent", "custom", "ignore")
IM_FIELDS = ("enabled", "token", "secret", "webhook", "app_id", "app_secret")
ILINK_BOOL_KEYS = ("enabled", "dispatch_task", "dispatch_discussion")
MAX_TEXT = 4000

# 统一分发：事件 → 通道矩阵。事件源（任务/验收/讨论/执行）一处发生，
# 微信（ilink）和飞书（imgateway）等多个通道同时触达，各自独立失败不互相影响。
DISPATCH_EVENTS = ("task", "review", "discussion", "run")
DISPATCH_CHANNELS = ("wechat", "feishu")
EVENT_LABELS = {
    "task": "任务变更（创建/更新/完成/删除）",
    "review": "验收进展（提交验收/通过/打回）",
    "discussion": "讨论进展（每轮主持人总结）",
    "run": "执行完成（群里/后台执行结束）",
}
CHANNEL_LABELS = {"wechat": "微信", "feishu": "飞书"}


def _default_dispatch() -> dict[str, Any]:
    return {
        # 事件 → {通道: 开关}；老配置里 ilink.dispatch_task/discussion 作为微信初始值迁移
        "events": {
            "task": {"wechat": True, "feishu": True},
            "review": {"wechat": True, "feishu": True},
            "discussion": {"wechat": True, "feishu": True},
            "run": {"wechat": True, "feishu": True},
        },
        # 执行完成后自动把任务 doing → review（待验收），验收结论再决定 done / 打回
        "auto_review": True,
    }

_LOCK = threading.RLock()
_CACHE: dict[str, Any] = {"path": "", "mtime": -1.0, "data": None}


def _default_im() -> dict[str, Any]:
    return {
        "enabled": False, "token": "", "secret": "", "webhook": "",
        "app_id": "", "app_secret": "",
    }


def _default_ilink() -> dict[str, Any]:
    return {
        "enabled": False, "bot_token": "", "bot_id": "", "user_id": "",
        "baseurl": "", "cursor": "", "dispatch_task": True,
        "dispatch_discussion": True, "push_user_id": "", "push_context": "",
    }


def _default_reply() -> dict[str, Any]:
    return {
        "enabled": True, "mode": "all", "default_reply": "",
        "liaison": {"id": "", "name": ""}, "persons": [],
    }


def _defaults() -> dict[str, Any]:
    return {
        "platforms": {p: _default_im() for p in PLATFORMS},
        "ilink": _default_ilink(),
        "reply": {p: _default_reply() for p in REPLY_PLATFORMS},
        "dispatch": _default_dispatch(),
    }


def config_path() -> Path:
    """配置文件路径：WORKBENCH_IM_CONFIG 优先，否则 data/im_config.json。"""
    return data_path("WORKBENCH_IM_CONFIG", "im_config.json")


def path() -> str:
    return str(config_path())


# ---------------------------------------------------------------------------
# 旧库迁移（只在配置文件不存在时做一次）
# ---------------------------------------------------------------------------


def _seed_from_db() -> dict[str, Any]:
    data = _defaults()
    try:
        from workbench.db import connection
        from workbench.models import ensure_tables

        ensure_tables()
        rows = connection().execute(
            "SELECT k, v FROM app_settings WHERE k LIKE 'im.%' OR k LIKE 'ilink.%'"
        ).fetchall()
    except Exception:
        return data
    for row in rows:
        try:
            key, raw = str(row["k"]), str(row["v"] if row["v"] is not None else "")
        except Exception:
            continue
        if key.startswith("im."):
            _, platform, field = (key.split(".", 2) + ["", ""])[:3]
            if platform in PLATFORMS and field in IM_FIELDS:
                data["platforms"][platform][field] = (
                    raw.strip() in ("1", "true", "yes", "on") if field == "enabled" else raw
                )
        elif key.startswith("ilink."):
            field = key.split(".", 1)[1]
            if field in data["ilink"]:
                data["ilink"][field] = (
                    raw.strip() in ("1", "true", "yes", "on")
                    if field in ILINK_BOOL_KEYS else raw
                )
    return data


# ---------------------------------------------------------------------------
# 读写
# ---------------------------------------------------------------------------


def _normalize(raw: Any) -> dict[str, Any]:
    data = _defaults()
    if not isinstance(raw, dict):
        return data
    platforms = raw.get("platforms") if isinstance(raw.get("platforms"), dict) else {}
    for p in PLATFORMS:
        src = platforms.get(p) if isinstance(platforms.get(p), dict) else {}
        dst = data["platforms"][p]
        for k in IM_FIELDS:
            if k not in src:
                continue
            dst[k] = bool(src[k]) if k == "enabled" else str(src[k] or "").strip()
    ilink = raw.get("ilink") if isinstance(raw.get("ilink"), dict) else {}
    dst_i = data["ilink"]
    for k in dst_i:
        if k not in ilink:
            continue
        dst_i[k] = bool(ilink[k]) if k in ILINK_BOOL_KEYS else str(ilink[k] or "")
    reply = raw.get("reply") if isinstance(raw.get("reply"), dict) else {}
    for p in REPLY_PLATFORMS:
        if isinstance(reply.get(p), dict):
            data["reply"][p] = _normalize_reply(reply[p])
    if isinstance(raw.get("dispatch"), dict):
        data["dispatch"] = _normalize_dispatch(raw["dispatch"], dst_i)
    else:
        # 老配置没有 dispatch 节：从 ilink 老开关迁移微信通道初值
        data["dispatch"] = _normalize_dispatch({}, dst_i)
    return data


def _normalize_dispatch(raw: dict[str, Any], ilink_cfg: dict[str, Any]) -> dict[str, Any]:
    """归一化分发矩阵。老配置（无 dispatch 节）用 ilink.dispatch_task/discussion
    的值作为微信通道的初始值，保证升级后行为不突变。"""
    out = _default_dispatch()
    if not isinstance(raw, dict):
        return out
    if "events" not in raw and "auto_review" not in raw:
        # 全新配置没有 dispatch 节：从老 ilink 开关迁移微信通道初值
        out["events"]["task"]["wechat"] = bool(ilink_cfg.get("dispatch_task"))
        out["events"]["discussion"]["wechat"] = bool(ilink_cfg.get("dispatch_discussion"))
        return out
    events = raw.get("events") if isinstance(raw.get("events"), dict) else {}
    for ev in DISPATCH_EVENTS:
        chans = events.get(ev) if isinstance(events.get(ev), dict) else {}
        for ch in DISPATCH_CHANNELS:
            if ch in chans:
                out["events"][ev][ch] = bool(chans[ch])
    out["auto_review"] = bool(raw.get("auto_review", True))
    push = raw.get("feishu_push") if isinstance(raw.get("feishu_push"), dict) else {}
    if push.get("user"):
        out["feishu_push"] = {
            "user": str(push.get("user") or "")[:120],
            "last_msg_id": str(push.get("last_msg_id") or "")[:120],
            "at": str(push.get("at") or ""),
        }
    return out


def _normalize_reply(raw: dict[str, Any]) -> dict[str, Any]:
    out = _default_reply()
    out["enabled"] = bool(raw.get("enabled", True))
    mode = str(raw.get("mode") or "all").strip().lower()
    out["mode"] = mode if mode in REPLY_MODES else "all"
    out["default_reply"] = str(raw.get("default_reply") or "")[:MAX_TEXT]
    liaison = raw.get("liaison") if isinstance(raw.get("liaison"), dict) else {}
    out["liaison"] = {
        "id": str(liaison.get("id") or "").strip()[:64],
        "name": str(liaison.get("name") or "").strip()[:60],
    }
    persons: list[dict[str, str]] = []
    for item in raw.get("persons") or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()[:120]
        if not pid:
            continue
        pmode = str(item.get("mode") or "agent").strip().lower()
        if pmode not in PERSON_MODES:
            pmode = "agent"
        persons.append({
            "id": pid,
            "name": str(item.get("name") or "").strip()[:60],
            "mode": pmode,
            "reply": str(item.get("reply") or "")[:MAX_TEXT],
        })
    out["persons"] = persons
    return out


def _read_file(p: Path) -> dict[str, Any]:
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        # 文件坏了：留一份备份再从旧库/默认值重建，避免直接覆盖丢内容
        try:
            shutil.copy(p, p.with_suffix(p.suffix + ".broken"))
        except Exception:
            pass
        return _seed_from_db()
    return _normalize(raw)


def _write(data: dict[str, Any]) -> None:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass
    with _LOCK:
        _CACHE.update({"path": str(p), "mtime": _mtime(p), "data": data})


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except Exception:
        return -1.0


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


def load() -> dict[str, Any]:
    """读取当前配置（自动建文件 / 迁移旧库）。"""
    return json.loads(json.dumps(_load(), ensure_ascii=False))


def _mutate(fn) -> Any:
    with _LOCK:
        data = json.loads(json.dumps(_load(), ensure_ascii=False))
        result = fn(data)
        _write(data)
        return result


# ---------------------------------------------------------------------------
# 平台配置（imgateway）
# ---------------------------------------------------------------------------


def check_platform(platform: str, allowed: tuple[str, ...]) -> str:
    p = str(platform or "").strip().lower()
    if p not in allowed:
        raise ValueError(f"平台只能是 {'/'.join(allowed)}")
    return p


_check_platform = check_platform


def im_get(platform: str) -> dict[str, Any]:
    p = _check_platform(platform, PLATFORMS)
    return dict(_load()["platforms"][p])


def im_update(platform: str, updates: dict[str, Any]) -> dict[str, Any]:
    p = _check_platform(platform, PLATFORMS)

    def _do(data: dict[str, Any]) -> dict[str, Any]:
        target = data["platforms"][p]
        for key in IM_FIELDS:
            if key not in updates:
                continue
            if key == "enabled":
                target[key] = bool(updates[key])
            else:
                target[key] = str(updates[key] or "").strip()
        return dict(target)

    return _mutate(_do)


# ---------------------------------------------------------------------------
# 个人微信 iLink 配置
# ---------------------------------------------------------------------------


def ilink_get(key: str, default: str = "") -> str:
    raw = _load()["ilink"].get(key, default)
    if key in ILINK_BOOL_KEYS:
        return "1" if bool(raw) else "0"
    return str(raw if raw is not None else default)


def ilink_set(key: str, value: Any) -> None:
    if key not in _default_ilink():
        return

    def _do(data: dict[str, Any]) -> None:
        if key in ILINK_BOOL_KEYS:
            data["ilink"][key] = str(value).strip().lower() in ("1", "true", "yes", "on")
        else:
            data["ilink"][key] = str(value or "")

    _mutate(_do)


# ---------------------------------------------------------------------------
# 回复规则
# ---------------------------------------------------------------------------


def get_reply(platform: str) -> dict[str, Any]:
    p = _check_platform(platform, REPLY_PLATFORMS)
    return json.loads(json.dumps(_load()["reply"][p], ensure_ascii=False))


def set_reply(platform: str, payload: dict[str, Any]) -> dict[str, Any]:
    p = _check_platform(platform, REPLY_PLATFORMS)
    normalized = _normalize_reply(payload or {})

    def _do(data: dict[str, Any]) -> dict[str, Any]:
        data["reply"][p] = normalized
        return json.loads(json.dumps(normalized, ensure_ascii=False))

    return _mutate(_do)


def resolve_reply(platform: str, user: str) -> dict[str, Any]:
    """按平台回复规则决定这条消息怎么回：agent / custom / ignore。

    设置联络员（``liaison``）时，agent 动作由联络员的 Agent 回复；否则走工作台默认 Agent。
    按发送人的个人规则（ignore / custom）仍然优先，用于个别例外。
    """
    rule = get_reply(platform)
    uid = str(user or "").strip()
    default_reply = rule.get("default_reply") or ""
    liaison = rule.get("liaison") or {"id": "", "name": ""}
    person = None
    if uid:
        low = uid.lower()
        for item in rule["persons"]:
            if item.get("id", "").lower() == low:
                person = item
                break
    ignored = {
        "action": "ignore", "text": "", "default_reply": default_reply,
        "person": person, "liaison": liaison, "responder": "ignored",
    }
    if not rule.get("enabled") or rule.get("mode") == "off":
        return ignored
    if person:
        mode = person.get("mode") or "agent"
        if mode == "ignore":
            return ignored
        if mode == "custom":
            text = person.get("reply") or default_reply or "收到"
            return {
                "action": "custom", "text": text, "default_reply": default_reply,
                "person": person, "liaison": liaison, "responder": "custom",
            }
        return {
            "action": "agent", "text": "", "default_reply": default_reply,
            "person": person, "liaison": liaison,
            "responder": "liaison" if liaison.get("id") else "default",
        }
    if rule.get("mode") == "whitelist":
        return ignored
    return {
        "action": "agent", "text": "", "default_reply": default_reply,
        "person": None, "liaison": liaison,
        "responder": "liaison" if liaison.get("id") else "default",
    }


# ---------------------------------------------------------------------------
# 统一分发：事件 × 通道矩阵
# ---------------------------------------------------------------------------

def get_dispatch() -> dict[str, Any]:
    """读分发矩阵（含 auto_review 开关）。"""
    return json.loads(json.dumps(_load()["dispatch"], ensure_ascii=False))


def dispatch_enabled(event: str, channel: str) -> bool:
    """该事件在该通道是否开启。event/channel 不合法时返回 False。"""
    ev = str(event or "").strip().lower()
    ch = str(channel or "").strip().lower()
    if ev not in DISPATCH_EVENTS or ch not in DISPATCH_CHANNELS:
        return False
    return bool(_load()["dispatch"]["events"].get(ev, {}).get(ch, False))


def set_dispatch_enabled(event: str, channel: str, enabled: bool) -> dict[str, Any]:
    """改一个矩阵单元；返回更新后的分发配置。"""
    ev = str(event or "").strip().lower()
    ch = str(channel or "").strip().lower()
    if ev not in DISPATCH_EVENTS:
        raise ValueError(f"事件只能是 {'/'.join(DISPATCH_EVENTS)}")
    if ch not in DISPATCH_CHANNELS:
        raise ValueError(f"通道只能是 {'/'.join(DISPATCH_CHANNELS)}")

    def _do(data: dict[str, Any]) -> dict[str, Any]:
        data["dispatch"]["events"][ev][ch] = bool(enabled)
        # 微信通道的开关同步写回老字段，兼容只读老字段的代码
        if ch == "wechat":
            if ev == "task":
                data["ilink"]["dispatch_task"] = bool(enabled)
            elif ev == "discussion":
                data["ilink"]["dispatch_discussion"] = bool(enabled)
        return json.loads(json.dumps(data["dispatch"], ensure_ascii=False))

    return _mutate(_do)


def set_auto_review(enabled: bool) -> dict[str, Any]:
    """自动验收开关：执行完成后任务自动 doing → review。"""

    def _do(data: dict[str, Any]) -> dict[str, Any]:
        data["dispatch"]["auto_review"] = bool(enabled)
        return json.loads(json.dumps(data["dispatch"], ensure_ascii=False))

    return _mutate(_do)


# ---------------------------------------------------------------------------
# 飞书推送目标：收到飞书消息时记住会话（open_id + 最近 message_id），
# 主动推送时优先回复原消息，定位不到就按 open_id 直发，最后退 webhook。
# ---------------------------------------------------------------------------

def _feishu_push_store() -> dict[str, Any]:
    data = _load()
    push = data.get("dispatch", {}).get("feishu_push")
    return push if isinstance(push, dict) else {}


def remember_feishu_push(user: str, msg_id: str = "") -> None:
    """飞书通道收到消息时记住会话上下文，供主动推送定位。"""

    def _do(data: dict[str, Any]) -> None:
        push = data["dispatch"].setdefault("feishu_push", {})
        push["user"] = str(user or "")[:120]
        if msg_id:
            push["last_msg_id"] = str(msg_id)[:120]
        push["at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    _mutate(_do)


def feishu_push_target() -> tuple[str, str]:
    """返回 (open_id, 最近消息id)：没有可用会话时 ("", "")。"""
    push = _feishu_push_store()
    return str(push.get("user") or ""), str(push.get("last_msg_id") or "")
