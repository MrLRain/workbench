"""系统通知：应用内通知中心 + 本机系统原生通知。

事件源（统一走 dispatch 分发时写入）：
- 任务变更 task / 验收进展 review / 讨论进展 discussion / 执行完成 run
- 等待审批 approval（runner 挂起审批卡 / 方案决策 / 轮次用尽时触发）

存储：data/notifications.json（可用 WORKBENCH_NOTIFY_FILE 覆盖），保留最近 100 条，
设置项与历史同文件：
    enabled   总开关
    events    {task, review, discussion, run, approval} 各事件开关
    native    本机系统原生通知（macOS 通知中心 / Windows Toast / Linux notify-send）
    browser   浏览器通知（页面在后台时由前端 Notification API 弹出；native 开启时不重复弹）
    sound     提示音（前端 WebAudio 短提示音）

原生通知用 argv 传参调用系统命令（osascript / powershell / notify-send），不拼 shell 字符串；
任何通知失败都只记结果，不影响业务主流程。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from workbench.config import data_path

EVENTS = ("task", "review", "discussion", "run", "approval")
EVENT_LABELS = {
    "task": "任务变更",
    "review": "验收进展",
    "discussion": "讨论进展",
    "run": "执行完成",
    "approval": "等待审批",
    "test": "测试通知",
}
MAX_ITEMS = 100
MAX_BODY = 800
_LOCK = threading.RLock()


def _default_settings() -> dict[str, Any]:
    return {
        "enabled": True,
        "events": {ev: True for ev in EVENTS},
        "native": True,
        "browser": False,
        "sound": True,
    }


def _defaults() -> dict[str, Any]:
    return {"seq": 0, "settings": _default_settings(), "items": []}


def file_path() -> Path:
    return data_path("WORKBENCH_NOTIFY_FILE", "notifications.json")


def path() -> str:
    return str(file_path())


def _normalize(raw: Any) -> dict[str, Any]:
    out = _defaults()
    if not isinstance(raw, dict):
        return out
    try:
        out["seq"] = int(raw.get("seq") or 0)
    except Exception:
        out["seq"] = 0
    settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    defaults = _default_settings()
    for key in ("enabled", "native", "browser", "sound"):
        if key in settings:
            out["settings"][key] = bool(settings[key])
    events = settings.get("events") if isinstance(settings.get("events"), dict) else {}
    for ev in EVENTS:
        if ev in events:
            out["settings"]["events"][ev] = bool(events[ev])
    items: list[dict[str, Any]] = []
    for item in raw.get("items") or []:
        if not isinstance(item, dict):
            continue
        try:
            nid = int(item.get("id") or 0)
        except Exception:
            nid = 0
        if nid <= 0:
            continue
        items.append({
            "id": nid,
            "ts": float(item.get("ts") or 0),
            "at": str(item.get("at") or ""),
            "event": str(item.get("event") or "system"),
            "title": str(item.get("title") or "")[:160],
            "body": str(item.get("body") or "")[:MAX_BODY],
            "read": bool(item.get("read", False)),
        })
    items.sort(key=lambda x: x["id"])
    out["items"] = items[-MAX_ITEMS:]
    out["seq"] = max(out["seq"], max((x["id"] for x in out["items"]), default=0))
    return out


def _read(p: Path) -> dict[str, Any]:
    try:
        return _normalize(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return _defaults()


def _write(data: dict[str, Any]) -> None:
    p = file_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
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


def _load() -> dict[str, Any]:
    p = file_path()
    if not p.exists():
        data = _defaults()
        _write(data)
        return data
    return _read(p)


def _mutate(fn):
    with _LOCK:
        data = _load()
        result = fn(data)
        _write(data)
        return result


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------

def native_supported() -> bool:
    if sys.platform == "darwin":
        return bool(shutil.which("osascript"))
    if sys.platform.startswith("win"):
        return bool(shutil.which("powershell") or shutil.which("pwsh"))
    return bool(shutil.which("notify-send"))


def get_settings() -> dict[str, Any]:
    return json.loads(json.dumps(_load()["settings"], ensure_ascii=False))


def set_settings(payload: dict[str, Any]) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}

    def _do(data: dict[str, Any]) -> dict[str, Any]:
        s = data["settings"]
        for key in ("enabled", "native", "browser", "sound"):
            if key in payload:
                s[key] = bool(payload[key])
        events = payload.get("events")
        if isinstance(events, dict):
            for ev in EVENTS:
                if ev in events:
                    s["events"][ev] = bool(events[ev])
        return json.loads(json.dumps(s, ensure_ascii=False))

    return _mutate(_do)


# ---------------------------------------------------------------------------
# 原生系统通知
# ---------------------------------------------------------------------------

def _native_send(title: str, body: str) -> dict[str, Any]:
    title = str(title or "Workbench")[:120]
    body = str(body or "")[:400]
    try:
        if sys.platform == "darwin":
            exe = shutil.which("osascript")
            if not exe:
                return {"ok": False, "why": "no-osascript"}
            script = (
                "on run argv\n"
                "  set t to item 1 of argv\n"
                "  set b to item 2 of argv\n"
                "  display notification b with title t\n"
                "end run"
            )
            res = subprocess.run([exe, "-e", script, title, body], capture_output=True, timeout=5)
            return {"ok": res.returncode == 0, "via": "osascript",
                    "why": "" if res.returncode == 0 else (res.stderr or b"")[:160].decode("utf-8", "replace")}
        if sys.platform.startswith("win"):
            exe = shutil.which("powershell") or shutil.which("pwsh")
            if not exe:
                return {"ok": False, "why": "no-powershell"}
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
                "$t = [System.Security.SecurityElement]::Escape($env:WB_NOTIFY_TITLE);"
                "$b = [System.Security.SecurityElement]::Escape($env:WB_NOTIFY_BODY);"
                "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
                "$xml.LoadXml(\"<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual></toast>\");"
                "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml;"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Workbench').Show($toast)"
            )
            env = dict(os.environ, WB_NOTIFY_TITLE=title, WB_NOTIFY_BODY=body)
            res = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", script],
                                 capture_output=True, timeout=8, env=env)
            return {"ok": res.returncode == 0, "via": "powershell",
                    "why": "" if res.returncode == 0 else (res.stderr or b"")[:160].decode("utf-8", "replace")}
        exe = shutil.which("notify-send")
        if not exe:
            return {"ok": False, "why": "no-notify-send"}
        res = subprocess.run([exe, "--app-name=Workbench", title, body], capture_output=True, timeout=5)
        return {"ok": res.returncode == 0, "via": "notify-send",
                "why": "" if res.returncode == 0 else (res.stderr or b"")[:160].decode("utf-8", "replace")}
    except Exception as exc:
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"[:160]}


# ---------------------------------------------------------------------------
# 发送 / 列表 / 已读
# ---------------------------------------------------------------------------

def emit(event: str, title: str, body: str = "", *, force: bool = False,
         native: bool | None = None) -> dict[str, Any]:
    """写入一条通知；按设置决定是否发本机原生通知。返回通知项（含 native 结果）。"""
    ev = str(event or "system").strip().lower()
    if ev not in EVENT_LABELS:
        ev = "system"
    title = str(title or EVENT_LABELS.get(ev, "系统通知")).strip()[:160] or "系统通知"
    body = str(body or "").strip()[:MAX_BODY]
    result: dict[str, Any] = {"stored": False, "native": None}

    def _do(data: dict[str, Any]) -> dict[str, Any]:
        settings = data["settings"]
        if not force:
            if not settings.get("enabled", True):
                result["skipped"] = "disabled"
                return {}
            if ev in EVENTS and not settings.get("events", {}).get(ev, True):
                result["skipped"] = f"event-disabled:{ev}"
                return {}
        data["seq"] = int(data.get("seq") or 0) + 1
        now = time.time()
        item = {
            "id": data["seq"],
            "ts": now,
            "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "event": ev,
            "title": title,
            "body": body,
            "read": False,
        }
        data["items"].append(item)
        if len(data["items"]) > MAX_ITEMS:
            data["items"] = data["items"][-MAX_ITEMS:]
        result["stored"] = True
        result["item"] = item
        result["native_on"] = bool(settings.get("native", True)) and native is not False
        return {}

    _mutate(_do)
    item = result.get("item")
    if item is None:
        return {"stored": False, "skipped": result.get("skipped", "disabled"), "native": None}
    if result.get("native_on") and native_supported():
        ns = _native_send(title, body)
        result["native"] = ns
    return {**item, "stored": True, "native": result["native"]}


def _public(item: dict[str, Any]) -> dict[str, Any]:
    return {k: item.get(k) for k in ("id", "ts", "at", "event", "title", "body", "read")}


def state(after: int = 0, limit: int = 40) -> dict[str, Any]:
    """通知中心状态：未读计数 + 通知列表（新→旧）。after>0 时只返回 id>after 的新通知。"""
    data = _load()
    items = data["items"]
    if after and after > 0:
        picked = [x for x in items if int(x["id"]) > int(after)]
    else:
        picked = items[-max(1, min(int(limit or 40), MAX_ITEMS)):]
    picked = sorted(picked, key=lambda x: x["id"], reverse=True)
    unread = sum(1 for x in items if not x.get("read"))
    return {
        "items": [_public(x) for x in picked],
        "unread": unread,
        "last_id": max((int(x["id"]) for x in items), default=0),
        "settings": data["settings"],
        "native_supported": native_supported(),
        "event_labels": EVENT_LABELS,
        "events": list(EVENTS),
        "config_file": path(),
    }


def mark_read(ids: list[int] | None = None, all_: bool = False) -> dict[str, Any]:
    wanted: set[int] = set()
    for raw in ids or []:
        try:
            wanted.add(int(raw))
        except Exception:
            continue

    def _do(data: dict[str, Any]) -> dict[str, Any]:
        changed = 0
        for item in data["items"]:
            if all_ or int(item["id"]) in wanted:
                if not item.get("read"):
                    item["read"] = True
                    changed += 1
        return {"changed": changed, "unread": sum(1 for x in data["items"] if not x.get("read"))}

    return _mutate(_do)


def clear() -> dict[str, Any]:
    def _do(data: dict[str, Any]) -> dict[str, Any]:
        n = len(data["items"])
        data["items"] = []
        return {"cleared": n, "unread": 0}

    return _mutate(_do)


def test(title: str = "", body: str = "") -> dict[str, Any]:
    return emit(
        "test",
        (title or "").strip() or "Workbench 测试通知",
        (body or "").strip() or "系统通知已配置成功，任务与审批事件会这样提醒你。",
        force=True,
    )


def from_dispatch(event: str, text: str, head: str = "") -> dict[str, Any] | None:
    """事件分发（任务/验收/讨论/执行）统一入口：转成一条应用内 + 系统通知。"""
    ev = str(event or "").strip().lower()
    if ev not in EVENTS:
        return None
    try:
        body = str(text or "").strip()
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        # 首行可能只是【验收】【执行完成】这类抬头：剥掉它，用正文首行做标题
        if lines and lines[0].startswith("【") and "】" in lines[0]:
            lines = lines[1:]
        first = lines[0] if lines else ""
        label = EVENT_LABELS.get(ev, "系统通知")
        title = f"{label}：{first[:42]}" if first and first != label else label
        rest = "\n".join(lines[1:]).strip() if len(lines) > 1 else body
        return emit(ev, title, (rest or body)[:600])
    except Exception:
        return None
