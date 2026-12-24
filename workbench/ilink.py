"""个人微信扫码绑定（腾讯官方 iLink Bot API）。

与 imgateway.py 的「公众号/企微服务器配置」是两条完全不同的通道：
- imgateway：平台回调推消息进来（要 Token/AESKey/Webhook + 公网地址）
- ilink：本机主动长轮询拉消息（只要手机扫码），官方合规通道，不用公网 IP

协议：HTTPS + JSON，域名 ilinkai.weixin.qq.com，长轮询 35s + 游标推进。
凭证存本地 app_settings（与模型 Key 同口径），只回掩码，不进日志。

流程：
    begin_login()  → 拿二维码 → 后台线程轮询扫码状态
    PIN 校验       → submit_pin()（手机弹数字时）
    confirmed      → 保存 bot_token/baseurl/bot_id/user_id → 启动收消息线程
    getupdates     → 逐条文本消息 → engine.handle → sendmessage 回传

安全边界（与 imgateway 一致）：
- 消息走 engine.handle，权限/工具白名单与网页端完全相同，手机不是特权通道。
- 同一 message_id 去重；token 永不出现在 API 响应与日志；只发 HTTPS。
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from workbench import engine, imstore, persona

DEFAULT_BASE = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "3.0.1"          # 协议要求三段版本号；后台按前三位识别
APP_CLIENT_VERSION = "196609"      # 0x00030001 的十进制（3.0.1）
APP_ID = "bot"
REQUEST_TIMEOUT = 45               # 长轮询 35s + 余量
MAX_TEXT = 4000
PREFIX = "ilink."
DISPATCH_TASK_KEY = PREFIX + "dispatch_task"
DISPATCH_DISCUSSION_KEY = PREFIX + "dispatch_discussion"
PUSH_USER_KEY = PREFIX + "push_user_id"
PUSH_CTX_KEY = PREFIX + "push_context"

# 内存态：扫码会话 + 运行状态（不持久化 token 以外的敏感数据）
_state: dict[str, Any] = {
    "qrcode": "",
    "qr_content": "",
    "qr_status": "idle",     # idle/waiting/scaned/need_verifycode/confirmed/error/expired
    "qr_error": "",
    "need_pin": False,
    "refresh_count": 0,
    "login_thread": None,
    "monitor_thread": None,
    "monitor_error": "",
    "last_message_at": 0,
    "processed": 0,
    "recent": [],
}
_lock = threading.RLock()
_seen: dict[str, float] = {}
_stop = threading.Event()


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------


def _uin() -> str:
    """随机 uint32 的十进制字符串再做 base64（防重放）。"""
    return base64.b64encode(str(random.randint(0, 2**32 - 1)).encode()).decode()


def _headers(token: str = "", *, with_auth: bool = True, app_only: bool = False) -> dict[str, str]:
    h: dict[str, str] = {}
    if app_only:
        # 扫码状态轮询：只带应用头，不带 Bot 鉴权
        h["iLink-App-Id"] = APP_ID
        h["iLink-App-ClientVersion"] = APP_CLIENT_VERSION
        return h
    h["Content-Type"] = "application/json"
    h["AuthorizationType"] = "ilink_bot_token"
    h["X-WECHAT-UIN"] = _uin()
    h["iLink-App-Id"] = APP_ID
    h["iLink-App-ClientVersion"] = APP_CLIENT_VERSION
    if with_auth and token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _base_info() -> dict[str, str]:
    return {"channel_version": CHANNEL_VERSION, "bot_agent": "Workbench/1.0"}


def _request(
    url: str, method: str = "GET", body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None, timeout: int = REQUEST_TIMEOUT,
) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw else {}


def _post(path: str, body: dict[str, Any], token: str = "", base: str = "", timeout: int = REQUEST_TIMEOUT) -> dict[str, Any]:
    return _request(
        (base or _base()) + path, "POST", body, _headers(token), timeout,
    )


def _get(key: str, default: str = "") -> str:
    return imstore.ilink_get(key, default)


def _base() -> str:
    return (_get("baseurl", "") or DEFAULT_BASE).rstrip("/")


def _token() -> str:
    return _get("bot_token", "")


def _mask(value: str) -> str:
    if not value:
        return ""
    return value[:4] + "***" + value[-4:] if len(value) > 10 else "***"


def _set(field: str, value: str) -> None:
    imstore.ilink_set(field, value)


def _flag(name: str, default: bool = True) -> bool:
    return _get(name, "1" if default else "0") == "1"


def dispatch_config() -> dict[str, bool]:
    """主动分发开关；默认开，老绑定也立即生效。"""
    return {
        "task": _flag("dispatch_task"),
        "discussion": _flag("dispatch_discussion"),
    }


def set_dispatch(task: bool | None = None, discussion: bool | None = None) -> dict[str, bool]:
    if task is not None:
        _set("dispatch_task", "1" if task else "0")
    if discussion is not None:
        _set("dispatch_discussion", "1" if discussion else "0")
    return dispatch_config()


# --------------------------------------------------------------------------
# 绑定状态
# --------------------------------------------------------------------------


def status() -> dict[str, Any]:
    """前端展示用：只回掩码，绝不回 token。"""
    with _lock:
        return {
            "platform": "wechat-ilink",
            "label": "个人微信（扫码）",
            "bound": bool(_token()),
            "bot_id_masked": _mask(_get("bot_id", "")),
            "user_id_masked": _mask(_get("user_id", "")),
            "enabled": _get("enabled", "0") == "1",
            "qr_status": _state["qr_status"],
            "need_pin": _state["need_pin"],
            "qr_error": _state["qr_error"][:200],
            "monitor_error": _state["monitor_error"][:200],
            "monitor_alive": bool(
                _state["monitor_thread"] and _state["monitor_thread"].is_alive()
            ),
            "last_message_at": _state["last_message_at"],
            "processed": _state["processed"],
            "dispatch": dispatch_config(),
            "reply": imstore.get_reply("ilink"),
            "recent": list(_state["recent"]),
            "config_file": imstore.path(),
        }


def qrcode_svg() -> bytes:
    """生成当前二维码的 SVG（纯 Python，无 Pillow 依赖），供 <img src> 直接显示。"""
    import io

    import qrcode
    from qrcode.image.svg import SvgPathImage

    with _lock:
        content = _state["qr_content"]
    if not content:
        raise ValueError("当前没有待扫码的二维码，请先获取二维码")
    img = qrcode.make(content, image_factory=SvgPathImage,
                      box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------
# 扫码登录
# --------------------------------------------------------------------------


def _fetch_qrcode() -> dict[str, Any]:
    """本人绑定：POST get_bot_qrcode，body 只有 local_token_list。"""
    body: dict[str, Any] = {"local_token_list": []}
    old = _token()
    if old:
        body["local_token_list"] = [old[:80]]
    data = _post("/ilink/bot/get_bot_qrcode?bot_type=3", body, token="", timeout=20)
    qr = str(data.get("qrcode") or "")
    content = str(data.get("qrcode_img_content") or "")
    if not qr or not content:
        raise ValueError("微信未返回二维码，请稍后重试")
    with _lock:
        _state["qrcode"] = qr
        _state["qr_content"] = content
        _state["qr_status"] = "waiting"
        _state["qr_error"] = ""
        _state["need_pin"] = False
    return {"qrcode": qr, "qrcode_img_content": content}


def begin_login() -> dict[str, Any]:
    """获取二维码并启动后台扫码状态轮询。"""
    global _stop
    result = _fetch_qrcode()
    _stop = threading.Event()
    with _lock:
        old = _state["login_thread"]
        if old and old.is_alive():
            old.join(timeout=1)
        t = threading.Thread(target=_login_loop, name="wb-ilink-login", daemon=True)
        _state["login_thread"] = t
        t.start()
    return {**result, "status": status()}


def submit_pin(code: str) -> dict[str, Any]:
    """手机弹出数字时提交 PIN（存内存，下一轮轮询带上）。"""
    code = (code or "").strip()
    if not code.isdigit():
        raise ValueError("请输入手机显示的数字")
    with _lock:
        _state["pin"] = code
        _state["need_pin"] = False
        _state["qr_status"] = "waiting"
    return status()


def _login_loop() -> None:
    """长轮询扫码状态，直到 confirmed / 失败 / 停止。"""
    host = DEFAULT_BASE
    qr = ""
    with _lock:
        qr = _state["qrcode"]
    while not _stop.is_set():
        try:
            params = {"qrcode": qr}
            with _lock:
                pin = _state.pop("pin", "")
            if pin:
                params["verify_code"] = pin
            url = host + "/ilink/bot/get_qrcode_status?" + urllib.parse.urlencode(params)
            data = _request(url, "GET", headers=_headers(app_only=True), timeout=40)
            st = str(data.get("status") or "wait")
            with _lock:
                _state["qr_status"] = st
                _state["qr_error"] = str(data.get("errmsg") or "")[:200]

            if st == "wait":
                continue
            if "need_verifycode" in st:
                with _lock:
                    _state["need_pin"] = True
                    _state["qr_status"] = "need_verifycode"
                continue
            if st == "scaned":
                continue
            if st == "scaned_but_redirect" and data.get("redirect_host"):
                host = "https://" + str(data["redirect_host"]).rstrip("/")
                continue
            if st == "binded_redirect":
                with _lock:
                    _state["qr_status"] = "error"
                    _state["qr_error"] = "该微信已绑定到其它实例，请先在微信侧解绑"
                return
            if st in ("expired", "verify_code_blocked"):
                with _lock:
                    _state["refresh_count"] += 1
                    count = _state["refresh_count"]
                if count > 3:
                    with _lock:
                        _state["qr_status"] = "error"
                        _state["qr_error"] = "二维码多次过期，请重新开始"
                    return
                fresh = _fetch_qrcode()
                qr = fresh["qrcode"]
                continue
            if st == "confirmed":
                token = str(data.get("bot_token") or "")
                if not token:
                    with _lock:
                        _state["qr_status"] = "error"
                        _state["qr_error"] = "绑定成功但未拿到凭证，请重试"
                    return
                _set("bot_token", token)
                _set("bot_id", str(data.get("ilink_bot_id") or ""))
                _set("user_id", str(data.get("ilink_user_id") or ""))
                _set("baseurl", str(data.get("baseurl") or DEFAULT_BASE))
                _set("enabled", "1")
                _set("cursor", "")
                with _lock:
                    _state["qr_status"] = "confirmed"
                start_monitor()
                return
            # 未知状态：记下来继续轮询，避免版本差异直接断掉
            continue
        except Exception as exc:
            with _lock:
                _state["qr_status"] = "error"
                _state["qr_error"] = f"{type(exc).__name__}: {exc}"[:200]
            time.sleep(3)
            # 网络抖动后重试一次轮询，不立刻放弃
            with _lock:
                _state["qr_status"] = "waiting"
    return


def unbind() -> dict[str, Any]:
    """解绑：清空凭证并停掉收消息线程。"""
    global _stop
    _stop.set()
    for key in ("bot_token", "bot_id", "user_id", "baseurl", "cursor", "enabled", "push_user_id", "push_context"):
        _set(key, "")
    with _lock:
        _state["qr_status"] = "idle"
        _state["qr_content"] = ""
        _state["need_pin"] = False
        _state["monitor_error"] = ""
        _state["login_thread"] = None
        _state["monitor_thread"] = None
    return status()


# --------------------------------------------------------------------------
# 收消息 / 回复
# --------------------------------------------------------------------------


def _extract_text(msg: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in (msg.get("item_list") or []):
        if not isinstance(item, dict):
            continue
        if item.get("type") == 1 and isinstance(item.get("text_item"), dict):
            text = str((item["text_item"] or {}).get("text") or "")
            if text:
                parts.append(text)
        elif item.get("type") in (2, 3, 4, 5):
            parts.append("[图片/文件/语音，需模型支持]")
    return "\n".join(parts).strip()[:MAX_TEXT]


def send_text(
    to_user_id: str, context_token: str, text: str, timeout: int = REQUEST_TIMEOUT,
) -> dict[str, Any]:
    """回一条文本消息到微信；主动分发用较短超时，避免拖慢主流程。"""
    token = _token()
    if not token:
        return {"ok": False, "why": "not-bound"}
    import uuid

    body = {
        "msg": {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": "wb-" + uuid.uuid4().hex[:16],
            "message_type": 2,     # BOT
            "message_state": 2,    # FINISH
            "context_token": context_token,
            "item_list": [{"type": 1, "text_item": {"text": (text or "")[:MAX_TEXT]}}],
        },
        "base_info": _base_info(),
    }
    try:
        data = _post("/ilink/bot/sendmessage", body, token=token, timeout=timeout)
        ret = data.get("ret", 0)
        return {"ok": int(ret or 0) == 0, "response": str(data.get("errmsg") or "")[:120]}
    except Exception as exc:
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"[:160]}


# --------------------------------------------------------------------------
# 主动分发：任务执行 / 讨论进展
# --------------------------------------------------------------------------

_TASK_TOOLS = frozenset({"task_create", "task_update", "task_complete", "task_delete"})
_TASK_KIND_LABELS = {
    "created": "新建", "updated": "更新", "completed": "完成", "deleted": "删除",
}


def notify(text: str, event: str) -> dict[str, Any]:
    """把工作台事件推到微信；没有手机会话上下文时静默跳过。"""
    cfg = dispatch_config()
    if event not in cfg:
        return {"ok": False, "why": "unknown-event"}
    if not cfg[event]:
        return {"ok": False, "why": "disabled"}
    if _get("enabled", "0") != "1":
        return {"ok": False, "why": "not-bound"}
    user, ctx = _get("push_user_id", ""), _get("push_context", "")
    if not user or not ctx:
        return {"ok": False, "why": "手机还没发过消息，暂无可回复的微信会话"}
    head = "【任务执行】" if event == "task" else "【讨论进展】"
    return send_text(user, ctx, head + "\n" + str(text).strip()[:MAX_TEXT], timeout=12)


def dispatch_task_change(kind: str, task: dict[str, Any] | None, source: str = "") -> dict[str, Any]:
    """网页端或聊天端改动任务后，主动推一条微信通知。"""
    if source == "ilink":
        return {"ok": False, "why": "手机消息已直接回复"}  # 避免同一条指令回两次
    task = task or {}
    tid = task.get("id") or "?"
    title = str(task.get("title") or f"任务 #{tid}")[:120]
    lines = [f"#{tid} {_TASK_KIND_LABELS.get(kind, kind)}：{title}"]
    detail = []
    for key, label in (
        ("status_label", "状态"), ("priority_label", "优先级"),
        ("assignee", "负责人"), ("plan_date", "计划日"), ("summary", "说明"),
    ):
        val = task.get(key)
        if val:
            detail.append(f"{label} {str(val)[:60]}")
    if detail:
        lines.append(" · ".join(detail[:4]))
    if source == "web":
        lines.append("来源：网页端")
    elif source == "chat":
        lines.append("来源：对话指令")
    return notify("\n".join(lines), "task")


def dispatch_task_result(result: Any, session_id: str = "") -> list[dict[str, Any]]:
    """从一次对话的执行轨迹里提炼任务变更并分发。"""
    if str(session_id or "").startswith("ilink:"):
        return []
    actions = result.get("actions") if isinstance(result, dict) else getattr(result, "actions", None)
    out: list[dict[str, Any]] = []
    for act in actions or []:
        if not isinstance(act, dict) or not act.get("ok"):
            continue
        tool = str(act.get("tool") or "")
        if tool not in _TASK_TOOLS:
            continue
        data = act.get("data") or {}
        task = data.get("task") or {}
        if not task:
            # LLM 路径的 actions 没有 data，只能从工具输出里提炼任务号和标题
            found = re.search(r"#(\d+)(?:[：:]\s*([^\n，,。]{1,80}))?", str(act.get("output") or ""))
            if not found:
                continue
            task = {"id": int(found.group(1)), "title": (found.group(2) or "任务").strip()}
        if tool == "task_create":
            kind = "created"
        elif tool == "task_complete":
            kind = "completed"
        elif tool == "task_delete":
            kind = "deleted"
            if not task.get("id"):
                task = {"id": data.get("deleted"), "title": "已删除任务"}
        else:
            kind = "updated"
        out.append(dispatch_task_change(kind, task, source="chat"))
    return out


def dispatch_discussion(
    gid: int, group: dict[str, Any] | None, summary: dict[str, Any] | None,
    messages: list[dict[str, Any]] | None = None, member_total: int = 0,
) -> dict[str, Any]:
    """一轮讨论收尾：把轮次、澄清情况、全员总结进度和主持人总结推到微信。"""
    group, summary, msgs = group or {}, summary or {}, messages or []
    speakers = [
        m.get("speaker") for m in msgs
        if isinstance(m, dict) and m.get("kind") in ("speech", "host")
    ]
    replies = sum(1 for m in msgs if isinstance(m, dict) and m.get("kind") == "reply")
    personal = sum(1 for m in msgs if isinstance(m, dict) and m.get("kind") == "personal")
    attention = sum(
        1 for m in msgs
        if isinstance(m, dict) and (m.get("payload") or {}).get("needs_attention")
    )
    status = "已结束" if group.get("status") == "closed" else "进行中"
    lines = [
        f"群 #{gid}「{str(group.get('topic') or '')[:120]}」",
        f"第 {group.get('current_round', 0)} 轮 · {status} · 发言 {len(speakers)} 条 · 组内追问 {replies} 条 · "
        f"个人总结 {personal}/{member_total or '?'} · 待介入 {attention} 人",
        "主持人总结：" + str(summary.get("content") or "（无内容）")[:1200],
    ]
    return notify("\n".join(lines), "discussion")


def _handle_one(msg: dict[str, Any]) -> None:
    if int(msg.get("message_type") or 0) == 2:   # 跳过 bot 自己发的
        return
    msg_id = str(msg.get("message_id") or msg.get("seq") or "")
    if msg_id:
        now = time.time()
        with _lock:
            if now - _seen.get(msg_id, 0) < 600:
                return
            _seen[msg_id] = now
            if len(_seen) > 2000:
                for k in list(_seen)[:500]:
                    _seen.pop(k, None)
    text = _extract_text(msg)
    if not text:
        return
    user = str(msg.get("from_user_id") or "")[:80]
    ctx = str(msg.get("context_token") or "")
    # 记住手机会话上下文：网页/讨论里的事件才能主动推回同一个微信会话
    if user:
        _set("push_user_id", user)
    if ctx:
        _set("push_context", ctx)
    session = "ilink:wechat:" + (user or ctx[:40])
    rule = imstore.resolve_reply("ilink", user)
    action = rule["action"]
    responder = str(rule.get("responder") or "")
    if action == "ignore":
        _remember(user, text, "", action, {"ok": True, "via": "rule-ignore"}, "ignored")
        return
    try:
        if action == "custom":
            reply = (rule["text"] or "").strip()[:MAX_TEXT]
            responder = "custom"
        else:
            reply, responder, err = "", responder, ""
            # 本线程是独立 daemon，engine.handle / agent.handle 都是 coroutine，需要自己的事件循环
            try:
                reply = asyncio.run(_agent_reply(text, session, rule))
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"
            if not reply:
                # 聊天必须有回复：Agent 没产出或出错时用配置的兜底回复
                reply = (rule.get("default_reply") or "").strip()[:MAX_TEXT]
                if not reply:
                    reply = f"处理失败：{err}"[:300] if err else "（本轮没有生成回复）"
        sent = send_text(user, ctx, reply)
        _remember(user, text, reply, action, sent, responder)
        with _lock:
            _state["last_message_at"] = int(time.time())
            _state["processed"] += 1
            if sent.get("ok"):
                _state["monitor_error"] = ""
    except Exception as exc:
        with _lock:
            _state["monitor_error"] = f"{type(exc).__name__}: {exc}"[:200]
        _remember(user, text, "", action, {"ok": False, "why": f"{type(exc).__name__}: {exc}"[:160]}, responder)


async def _agent_reply(text: str, session: str, rule: dict[str, Any]) -> str:
    """配置了联络员就让 TA 的人员 Agent 回复（人设/权限/模型都是 TA 的），否则走默认 Agent。"""
    liaison = rule.get("liaison") or {}
    lid = str(liaison.get("id") or "")
    if lid:
        try:
            agent = await asyncio.to_thread(persona.agent_for, lid)
        except Exception:
            agent = None
        if agent is not None:
            out = await agent.handle(text, session_id=session)
            return str(out.get("reply") or "").strip()[:MAX_TEXT]
    result = await engine.handle(text, session)
    return (result.reply or "").strip()[:MAX_TEXT]


def _remember(user: str, text: str, reply: str, action: str, sent: dict[str, Any],
              responder: str = "") -> None:
    """最近消息/回复记录（只留最近 8 条，供页面排查「为什么没回」）。"""
    entry = {
        "at": time.strftime("%H:%M:%S"),
        "user": str(user or "")[:120],
        "text": str(text or "")[:80],
        "reply": str(reply or "")[:80],
        "action": action,
        "responder": responder,
        "sent_ok": bool(sent.get("ok")),
        "why": str(sent.get("why") or "")[:120],
    }
    with _lock:
        _state["recent"].append(entry)
        if len(_state["recent"]) > 8:
            del _state["recent"][:-8]


def _monitor_loop() -> None:
    cursor = _get("cursor", "")
    while not _stop.is_set():
        token = _token()
        if not token:
            return
        try:
            data = _post(
                "/ilink/bot/getupdates",
                {"get_updates_buf": cursor, "base_info": _base_info()},
                token=token,
            )
            ret = data.get("ret", 0)
            errcode = data.get("errcode", 0)
            if str(ret) in ("-14",) or str(errcode) in ("-14",):
                with _lock:
                    _state["monitor_error"] = "会话已过期（-14），请重新扫码绑定"
                unbind()
                return
            if ret not in (0, None, ""):
                with _lock:
                    _state["monitor_error"] = f"getupdates 返回 ret={ret} {data.get('errmsg','')}"[:200]
                time.sleep(5)
                continue
            next_cursor = str(data.get("get_updates_buf") or "")
            if next_cursor:
                cursor = next_cursor
                _set("cursor", cursor)
            msgs = [m for m in (data.get("msgs") or []) if isinstance(m, dict)]
            if msgs:
                with _lock:
                    _state["last_message_at"] = int(time.time())
            for msg in msgs:
                _handle_one(msg)
            with _lock:
                _state["monitor_error"] = ""
        except Exception as exc:
            with _lock:
                _state["monitor_error"] = f"{type(exc).__name__}: {exc}"[:200]
            time.sleep(5)


def start_monitor() -> dict[str, Any]:
    """启动后台收消息线程（已绑定时自动运行）。"""
    global _stop
    if not _token():
        return status()
    with _lock:
        t = _state["monitor_thread"]
        if t and t.is_alive():
            return status()
        _stop = threading.Event()
        t = threading.Thread(target=_monitor_loop, name="wb-ilink-monitor", daemon=True)
        _state["monitor_thread"] = t
        t.start()
    return status()


def boot() -> None:
    """服务启动时调用：已绑定则恢复收消息。"""
    if _token() and _get("enabled", "0") == "1":
        start_monitor()
