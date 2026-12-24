"""多端互通网关：企业微信 / 微信 / 飞书 → 统一收口到 engine.handle。

这是进化之路 L4。三种平台的回调协议不同，但本质都是「收到一条消息 → 让 Agent
处理 → 把回复发回去」。本模块把差异收敛成三个纯函数 + 一个编排入口：

    verify(platform, headers, body)  → 验签（纯函数，离线可测）
    parse(platform, payload)         → 统一消息 {user, text, session, msg_id}
    handle(platform, payload, ...)   → 调 engine.handle，返回回复与目标
    send(platform, target, text)     → 按平台格式发回去（可注入 sender 做测试）

凭证（token / secret / webhook）存在本地库的 ``app_settings``，跟模型 Key 一个口径，
不写进 .env、不进日志、不跟着 exe 跑到别的机器。验签用标准库实现，不引入新依赖。

安全边界：
- 验签失败一律拒绝（返回 None / 抛 ValueError），不让伪造消息进 Agent。
- 只发 HTTPS；消息长度、会话 ID 都有上限。
- msg_id 幂等：同一条消息 10 分钟内只处理一次，防平台重推。
- IM 走的是普通聊天入口（engine.handle），权限/工具白名单与网页端完全一致，
  不因为「从手机来」就放宽——手机只是入口，不是特权通道。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import asyncio
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Callable

from workbench import engine, imstore, persona

PLATFORMS = imstore.PLATFORMS
PLATFORM_LABELS = {"wecom": "企业微信", "wechat": "微信", "feishu": "飞书"}
MAX_TEXT = 4000
MAX_SESSION = 80
REQUEST_TIMEOUT = 6

# 出站发送器可注入：默认 _http_send，测试时替换成内存函数即可（零网络）
_sender: Callable[[str, str, str], dict[str, Any]] | None = None
_dedup: dict[str, float] = {}
_dedup_lock = threading.Lock()
FEISHU_API_BASE = "https://open.feishu.cn"
_feishu_tokens: dict[str, dict[str, Any]] = {}
_feishu_lock = threading.Lock()
_recent: dict[str, list[dict[str, Any]]] = {p: [] for p in PLATFORMS}


def _remember(platform: str, user: str, text: str, reply: str, action: str,
              sent: dict[str, Any], responder: str = "") -> None:
    """最近消息/回复记录（每平台留最近 8 条），页面上用来查用户 ID、排查没回复的原因。"""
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
    with _dedup_lock:
        rows = _recent.setdefault(platform, [])
        rows.append(entry)
        if len(rows) > 8:
            del rows[:-8]


def set_sender(fn: Callable[[str, str, str], dict[str, Any]] | None) -> None:
    """注入测试用发送器；传 None 恢复默认 HTTP 发送。"""
    global _sender
    _sender = fn


# ---------------------------------------------------------------------------
# 配置（存本地库，凭证不进 .env）
# ---------------------------------------------------------------------------


def get_config(platform: str) -> dict[str, Any]:
    platform = imstore.check_platform(platform, PLATFORMS)
    c = imstore.im_get(platform)
    return {
        "platform": platform,
        "label": PLATFORM_LABELS[platform],
        "token": c.get("token", ""),
        "secret": c.get("secret", ""),
        "webhook": c.get("webhook", ""),
        "app_id": c.get("app_id", ""),
        "app_secret": c.get("app_secret", ""),
        "enabled": bool(c.get("enabled")),
    }


def set_config(platform: str, payload: dict[str, Any]) -> dict[str, Any]:
    platform = imstore.check_platform(platform, PLATFORMS)
    # 凭证类字段留空表示「不改动」，避免页面/接口传空串把已保存的配置清空
    updates: dict[str, Any] = {}
    for k in imstore.IM_FIELDS:
        if k not in payload:
            continue
        if k == "enabled":
            updates[k] = bool(payload[k])
        else:
            val = str(payload[k] or "").strip()
            if val:
                updates[k] = val
    imstore.im_update(platform, updates)
    cfg = get_config(platform)
    # 与 status() 同一口径：只回掩码，绝不把明文凭证吐给响应体
    return {
        "platform": platform,
        "label": PLATFORM_LABELS[platform],
        "enabled": cfg["enabled"],
        "configured": _configured(cfg),
        "webhook_masked": _mask(cfg["webhook"]),
        "token_masked": _mask(cfg["token"]),
        "secret_masked": _mask(cfg["secret"]),
        "app_id_masked": _mask(cfg["app_id"]),
        "app_secret_masked": _mask(cfg["app_secret"]),
        "config_file": imstore.path(),
    }


def _configured(cfg: dict[str, Any]) -> bool:
    return bool(cfg.get("token") or cfg.get("secret") or cfg.get("app_id"))


def _mask(value: str) -> str:
    v = str(value or "")
    return (v[:6] + "***" + v[-4:]) if len(v) > 12 else ("***" if v else "")


def status() -> dict[str, Any]:
    """配置状态：只给掩码，绝不把 token/secret/webhook 明文吐给页面。"""
    out: dict[str, Any] = {}
    for p in PLATFORMS:
        cfg = get_config(p)
        masked = {
            "token_masked": _mask(cfg["token"]),
            "secret_masked": _mask(cfg["secret"]),
            "webhook_masked": _mask(cfg["webhook"]),
            "app_id_masked": _mask(cfg["app_id"]),
            "app_secret_masked": _mask(cfg["app_secret"]),
            "configured": _configured(cfg),
        }
        # 只保留非敏感字段，凭证明文键一律不返回
        clean = {
            k: v for k, v in cfg.items()
            if k not in ("token", "secret", "webhook", "app_id", "app_secret")
        }
        out[p] = {**clean, **masked, "reply": imstore.get_reply(p),
                  "recent": list(_recent.get(p, []))}
    out["_config_file"] = imstore.path()
    return out


# ---------------------------------------------------------------------------
# 验签（纯函数）
# ---------------------------------------------------------------------------


def verify(platform: str, headers: dict[str, Any], body: bytes = b"") -> bool:
    """校验回调签名。headers 键不区分大小写。

    - 企微 / 微信：signature = SHA1(sort(token, timestamp, nonce))，取小写比较。
    - 飞书：HMAC-SHA256(secret, timestamp + "\\n" + body)，base64 后比较。
    """
    platform = str(platform or "").strip().lower()
    cfg = get_config(platform)
    if not cfg["token"] and not cfg["secret"]:
        return False
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}

    if platform in ("wecom", "wechat"):
        token = cfg["token"]
        if not token:
            return False
        timestamp = h.get("timestamp", "")
        nonce = h.get("nonce", "")
        signature = h.get("signature", "")
        if not (timestamp and nonce and signature):
            return False
        raw = "".join(sorted([token, timestamp, nonce])).encode("utf-8")
        expect = hashlib.sha1(raw).hexdigest()
        return hmac.compare_digest(expect.lower(), signature.lower())

    if platform == "feishu":
        # 飞书：token 字段 = Encrypt Key（事件加密密钥），secret 字段 = Verification Token。
        # 配置了 Encrypt Key 时，回调头带 X-Lark-Signature = SHA256(timestamp + nonce + encrypt_key + body)。
        encrypt_key = cfg["token"]
        if not encrypt_key:
            # 明文模式：没有签名可验，靠事件体里的 Verification Token 校验（verify_token）
            return bool(cfg["secret"])
        timestamp = h.get("x-lark-request-timestamp", "")
        nonce = h.get("x-lark-request-nonce", "")
        signature = h.get("x-lark-signature", "")
        if not (timestamp and nonce and signature):
            return False
        raw = (timestamp + nonce + encrypt_key).encode("utf-8") + (body or b"")
        expect = hashlib.sha256(raw).hexdigest()
        return hmac.compare_digest(expect.lower(), signature.lower())

    return False


def verify_token(platform: str, payload: Any) -> bool:
    """飞书明文模式：校验事件体里的 Verification Token 是否一致。

    配置了 Encrypt Key 时验签已经覆盖完整性（且 body 加密），这里直接放行。
    """
    platform = str(platform or "").strip().lower()
    if platform != "feishu":
        return True
    cfg = get_config("feishu")
    if cfg["token"]:
        return True
    expect = cfg["secret"]
    if not expect:
        return False
    if not isinstance(payload, dict):
        return False
    got = str(payload.get("token") or "")
    if not got and isinstance(payload.get("header"), dict):
        got = str((payload["header"] or {}).get("token") or "")
    return hmac.compare_digest(expect, got)


def decrypt_payload(platform: str, payload: Any) -> dict[str, Any]:
    """飞书开启 Encrypt Key 后回调体是 {"encrypt": "<base64>"}，AES-256-CBC 解密。"""
    platform = str(platform or "").strip().lower()
    if platform != "feishu" or not isinstance(payload, dict) or "encrypt" not in payload:
        return payload if isinstance(payload, dict) else {}
    key_raw = get_config("feishu")["token"]
    if not key_raw:
        return {}
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        key = base64.b64decode(key_raw + "=" * (-len(key_raw) % 4))
        raw = base64.b64decode(str(payload.get("encrypt") or ""))
        if len(raw) < 32:
            return {}
        iv, ct = raw[:16], raw[16:]
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = decryptor.update(ct) + decryptor.finalize()
        pad = plain[-1] if plain else 0
        if 1 <= pad <= 16:
            plain = plain[:-pad]
        out = json.loads(plain.decode("utf-8"))
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def challenge(platform: str, headers: dict[str, Any]) -> str:
    """企微/微信接入时的 GET 验证：验签通过返回 echostr，否则空串。"""
    platform = str(platform or "").strip().lower()
    if platform not in ("wecom", "wechat") or not verify(platform, headers, b""):
        return ""
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    return h.get("echostr", "")[:200]


# ---------------------------------------------------------------------------
# 解析（纯函数）
# ---------------------------------------------------------------------------


@dataclass
class Incoming:
    platform: str
    user: str
    text: str
    session: str
    msg_id: str = ""
    # 飞书群里 @ 的人（含 open_id / name），供「圈人参与讨论」用；其它平台为空
    mentions: list[dict[str, Any]] = field(default_factory=list)
    chat_type: str = ""


def _parse_xml(raw: str) -> dict[str, str]:
    """企微/微信的 XML 回调：取需要的几个字段，忽略其余。"""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return {}
    out: dict[str, str] = {}
    for key in ("FromUserName", "Content", "MsgId", "MsgType", "AgentID", "ChatId"):
        node = root.find(key)
        if node is not None and node.text:
            out[key] = node.text
    return out


def _feishu_text(content: Any) -> str:
    """飞书 content 是 JSON 字符串：{"text":"..."}；@人 会带 <at> 标签，去掉。

    JSON 带转义引号时可能解析失败，用正则从原始串里兜底抠出 text，
    再统一清 <at> 标签——不让一条格式怪的 @消息直接丢掉。
    """
    import re

    text = ""
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
            text = (parsed.get("text") or parsed.get("content") or "") if isinstance(parsed, dict) else str(parsed)
        except (ValueError, TypeError):
            m = re.search(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', content)
            text = m.group(1) if m else content
            try:
                text = json.loads(f'"{text}"')  # 解转义
            except (ValueError, TypeError):
                pass
    elif isinstance(content, dict):
        text = content.get("text") or content.get("content") or ""
    else:
        text = str(content or "")
    text = re.sub(r"<at[^>]*>[^<]*</at>", "", str(text))
    # 群里 @机器人 时 content 里带 "@_user_1" 占位符（mentions.key），一并去掉
    text = re.sub(r"@_user_\d+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse(platform: str, payload: dict[str, Any] | str) -> Incoming | None:
    """把各平台的回调体解析成统一消息；无法解析返回 None。"""
    platform = str(platform or "").strip().lower()
    if platform not in PLATFORMS:
        return None
    data: dict[str, Any]
    if isinstance(payload, str):
        data = _parse_xml(payload)
        if not data:
            return None
    elif isinstance(payload, dict):
        data = payload
    else:
        return None

    if platform in ("wecom", "wechat"):
        text = str(data.get("Content") or "").strip()[:MAX_TEXT]
        if not text:
            return None
        user = str(data.get("FromUserName") or "").strip()[:80]
        chat = str(data.get("ChatId") or "").strip()
        session = f"im:{platform}:{chat or user}"[:MAX_SESSION]
        return Incoming(platform=platform, user=user, text=text,
                        session=session, msg_id=str(data.get("MsgId") or "")[:60])

    if platform == "feishu":
        event = data.get("event") if isinstance(data.get("event"), dict) else {}
        msg = event.get("message") if isinstance(event.get("message"), dict) else {}
        sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        # 飞书文本消息里 message_type=text；其它类型不接
        if msg and str(msg.get("message_type") or "") not in ("", "text"):
            return None
        text = _feishu_text(msg.get("content"))[:MAX_TEXT]
        if not text:
            return None
        user = str((sender.get("sender_id") or {}).get("open_id") or "")[:80]
        chat = str(msg.get("chat_id") or "")[:80]
        chat_type = str(msg.get("chat_type") or "")
        # @ 的人：mentions 里带 open_id / name，是「圈人参与讨论」的关键输入
        mentions: list[dict[str, Any]] = []
        raw_mentions = msg.get("mentions") or []
        if isinstance(raw_mentions, list):
            for m in raw_mentions:
                if not isinstance(m, dict):
                    continue
                mentions.append({
                    "open_id": str((m.get("id") or {}).get("open_id") or "")[:80],
                    "name": str(m.get("name") or "")[:40],
                })
        # feishu: 前缀让统一分发器识别「消息来自飞书」，任务指令不再重复推回飞书
        session = f"feishu:{chat or user}"[:MAX_SESSION]
        return Incoming(platform=platform, user=user, text=text, session=session,
                        msg_id=str(msg.get("message_id") or "")[:80],
                        mentions=mentions, chat_type=chat_type)
    return None


# ---------------------------------------------------------------------------
# 幂等
# ---------------------------------------------------------------------------


def _seen(msg_id: str) -> bool:
    if not msg_id:
        return False
    import time

    now = time.time()
    with _dedup_lock:
        last = _dedup.get(msg_id)
        if last and now - last < 600:
            return True
        _dedup[msg_id] = now
        return False


# ---------------------------------------------------------------------------
# 出站（可注入）
# ---------------------------------------------------------------------------


def _http_json(method: str, url: str, body: dict[str, Any], token: str = "") -> dict[str, Any]:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers, method=method,
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        raw = resp.read(4096).decode("utf-8", "replace")
    return json.loads(raw or "{}")


def _feishu_tenant_token(app_id: str, app_secret: str) -> str:
    """用飞书自建应用的 App ID / App Secret 换 tenant_access_token（带缓存）。"""
    cache_key = app_id + ":" + hashlib.sha256(app_secret.encode("utf-8")).hexdigest()[:12]
    now = time.time()
    with _feishu_lock:
        hit = _feishu_tokens.get(cache_key)
        if hit and now < float(hit.get("expire_at") or 0):
            return str(hit["token"])
    data = _http_json(
        "POST", FEISHU_API_BASE + "/open-apis/auth/v3/tenant_access_token/internal",
        {"app_id": app_id, "app_secret": app_secret},
    )
    token = str(data.get("tenant_access_token") or "")
    if not token:
        raise RuntimeError(str(data.get("msg") or "飞书未返回 tenant_access_token")[:160])
    ttl = int(data.get("expire") or 7200)
    with _feishu_lock:
        _feishu_tokens[cache_key] = {"token": token, "expire_at": now + max(60, ttl - 300)}
    return token


def _feishu_send(cfg: dict[str, Any], target: str, text: str, msg_id: str = "") -> dict[str, Any]:
    """飞书主动回复：优先回复原消息（群里/单聊都回到原会话），没有 message_id 时按 open_id 直发。"""
    token = _feishu_tenant_token(cfg["app_id"], cfg["app_secret"])
    content = json.dumps({"text": text[:MAX_TEXT]}, ensure_ascii=False)
    if msg_id:
        url = (FEISHU_API_BASE + "/open-apis/im/v1/messages/"
               + urllib.parse.quote(msg_id, safe="") + "/reply")
        body: dict[str, Any] = {"msg_type": "text", "content": content}
    elif target:
        url = FEISHU_API_BASE + "/open-apis/im/v1/messages?receive_id_type=open_id"
        body = {"receive_id": target, "msg_type": "text", "content": content}
    else:
        return {"ok": False, "why": "no-target"}
    data = _http_json("POST", url, body, token=token)
    code = int(data.get("code") or 0)
    if code == 0:
        return {"ok": True, "via": "feishu-api", "response": str(data.get("msg") or "ok")[:120]}
    return {"ok": False, "why": f"feishu-api code={code} {data.get('msg', '')}"[:200]}


def _webhook_send(cfg: dict[str, Any], platform: str, target: str, text: str) -> dict[str, Any]:
    url = cfg["webhook"]
    if not url:
        return {"ok": False, "why": "no-webhook", "text": text[:MAX_TEXT]}
    if not url.startswith("https://"):
        return {"ok": False, "why": "insecure-webhook", "text": text[:MAX_TEXT]}
    if platform == "feishu":
        body = {"msg_type": "text", "content": {"text": text[:MAX_TEXT]}}
    else:  # wecom / wechat 机器人 webhook 都是 msgtype/text/content
        body = {"msgtype": "text", "text": {"content": text[:MAX_TEXT]}}
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            raw = resp.read(2048).decode("utf-8", "replace")
        return {"ok": True, "via": "webhook", "response": raw[:200]}
    except Exception as exc:
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"[:200]}


def _http_send(platform: str, target: str, text: str, msg_id: str = "") -> dict[str, Any]:
    """默认发送：飞书优先走开放平台回复原消息（需 App ID/Secret），失败或未配置再退到 webhook。"""
    cfg = get_config(platform)
    if platform == "feishu" and cfg["app_id"] and cfg["app_secret"]:
        api_err = ""
        try:
            res = _feishu_send(cfg, target, text, msg_id)
            if res.get("ok"):
                return res
            api_err = str(res.get("why") or "")
        except Exception as exc:
            api_err = f"{type(exc).__name__}: {exc}"[:160]
        hook = _webhook_send(cfg, platform, target, text)
        if hook.get("ok"):
            return hook
        why = "；".join(x for x in (api_err, str(hook.get("why") or "")) if x)
        return {"ok": False, "why": why[:300], "text": text[:MAX_TEXT]}
    return _webhook_send(cfg, platform, target, text)


def send(platform: str, target: str, text: str, msg_id: str = "") -> dict[str, Any]:
    if _sender is not None:        return _sender(platform, target, text)
    return _http_send(platform, target, text, msg_id)


def push_text(platform: str, text: str) -> dict[str, Any]:
    """主动推送（不是回复）：飞书优先回复最近收到的消息定位会话，
    定位不到按记住的 open_id 直发，最后退 webhook。与 ilink.notify 同口径。"""
    p = str(platform or "").strip().lower()
    if p not in PLATFORMS:
        return {"ok": False, "why": "unknown-platform"}
    cfg = get_config(p)
    if not cfg["enabled"]:
        return {"ok": False, "why": "disabled"}
    if p == "feishu":
        user, last_msg = imstore.feishu_push_target()
        if user or last_msg:
            return send(p, user, text, last_msg)
        return {"ok": False, "why": "飞书还没收到过消息，暂无可推送的会话"}
    return _webhook_send(cfg, p, "", text)


# ---------------------------------------------------------------------------
# 编排入口
# ---------------------------------------------------------------------------


async def handle(
    platform: str,
    payload: dict[str, Any] | str,
    headers: dict[str, Any] | None = None,
    verify_sign: bool = True,
    body: bytes = b"",
    sender: Callable[[str, str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """一条 IM 消息的完整处理：验签 → 解析 → Agent → 回消息。

    ``verify_sign=False`` 只给本地自测用，生产路径不要关。
    """
    platform = str(platform or "").strip().lower()
    if platform not in PLATFORMS:
        raise ValueError(f"平台只能是 {'/'.join(PLATFORMS)}")
    cfg = get_config(platform)
    if not cfg["enabled"]:
        return {"ok": False, "why": "disabled", "platform": platform}
    if verify_sign and not verify(platform, headers or {}, body or b""):
        return {"ok": False, "why": "bad-signature", "platform": platform}
    incoming = parse(platform, payload)
    if incoming is None:
        return {"ok": False, "why": "unparsed", "platform": platform}
    if _seen(incoming.msg_id):
        return {"ok": False, "why": "duplicate", "platform": platform}

    # 主动分发要能定位回这个会话：飞书记住 open_id + 最近消息 id
    if platform == "feishu" and incoming.user:
        try:
            imstore.remember_feishu_push(incoming.user, incoming.msg_id)
        except Exception:
            pass

    # 回复规则：联络员（回复人）/ 按发送人的个人覆盖（固定回复 / 不回复），并保证有兜底回复
    rule = imstore.resolve_reply(platform, incoming.user)
    action = rule["action"]
    responder = str(rule.get("responder") or "")
    if action == "ignore":
        sent_ignore = {"ok": True, "via": "rule-ignore"}
        _remember(platform, incoming.user, incoming.text, "", action, sent_ignore, "ignored")
        return {
            "ok": True, "platform": platform, "user": incoming.user,
            "session": incoming.session, "msg_id": incoming.msg_id,
            "reply": "", "actions": 0, "action": "ignore",
            "responder": "ignored",
            "sent": sent_ignore,
        }

    # 飞书 @ 的人转成 engine 命令能识别的成员/点名（只在 Agent 分支生效）
    agent_text = _augment_with_mentions(incoming.text, incoming) if action not in ("ignore",) else incoming.text

    if action == "custom":
        reply = (rule["text"] or "").strip()[:MAX_TEXT]
        ok, actions, responder = True, 0, "custom"
    else:
        reply, actions, ok, responder = await _agent_answer(agent_text, incoming.session, rule)
        if not reply:
            reply = (rule.get("default_reply") or "").strip()[:MAX_TEXT]
            if not reply:
                reply = "（本轮没有生成回复）"

    if sender is None:
        sent = send(platform, incoming.user, reply, incoming.msg_id)
    else:
        sent = sender(platform, incoming.user, reply)
    _remember(platform, incoming.user, incoming.text, reply, action, sent, responder)
    return {
        "ok": ok,
        "platform": platform,
        "user": incoming.user,
        "session": incoming.session,
        "msg_id": incoming.msg_id,
        "reply": reply,
        "actions": actions,
        "action": action,
        "responder": responder,
        "sent": sent,
    }


def _augment_with_mentions(text: str, incoming: Incoming) -> str:
    """把飞书群里 @ 的人翻译成 engine 命令能识别的「成员 / 点名」信息。

    - 开群指令：「开群：话题 @张三 @李四」→ 补 `成员：张三、李四`
    - 发话题指令：「群 话题：xxx @张三」→ 末尾补 `（点名：张三）`，主持人下轮优先圈 TA
    - 其它指令不动；@ 的人匹配不到系统人员时给出提示，让用户知道需要先加人
    """
    if not incoming.mentions or incoming.platform != "feishu":
        return text
    from workbench import roles

    # people_for_mentions 会按 open_id/姓名匹配并自动回填新绑定
    people = roles.people_for_mentions(incoming.mentions)
    names = [p["name"] for p in people]
    known = "、".join(names)
    unmatched = [m.get("name") for m in incoming.mentions
                 if m.get("name") and not roles.find_by_name(m["name"])]

    is_create = bool(__import__("re").search(
        r"(开个?群|建个?群|开群讨论|开群|拉个?群|建群)", text))
    is_topic = bool(__import__("re").search(r"(话题|topic)\s*[:：]", text))
    if not is_create and not is_topic:
        return text
    if is_create:
        # 已有显式「成员：」就不覆盖
        if __import__("re").search(r"(成员|参与人?)\s*[:：]", text) or not known:
            hint = f"（@的人未匹配到系统人员：{'、'.join(unmatched)}，请先在人员页添加）" if unmatched else ""
            return text + hint
        return f"{text.rstrip()} 成员：{known}"
    # 发话题：把点名附在话题正文末尾
    if known:
        return f"{text.rstrip()}（点名：{known}）"
    return text


async def _agent_answer(text: str, session: str, rule: dict[str, Any]) -> tuple[str, int, bool, str]:
    """生成回复：配置了联络员就让 TA 的人员 Agent 回（人设/权限/模型都是 TA 的），
    否则走工作台默认 Agent。返回 (reply, actions, ok, responder)。
    """
    liaison = rule.get("liaison") or {}
    lid = str(liaison.get("id") or "")
    if lid:
        tag = "liaison:" + (str(liaison.get("name") or lid))
        try:
            agent = await asyncio.to_thread(persona.agent_for, lid)
        except Exception:
            agent = None
        if agent is not None:
            try:
                out = await agent.handle(text, session_id=session)
                reply = str(out.get("reply") or "").strip()[:MAX_TEXT]
                return reply, len(out.get("actions") or []), True, tag
            except Exception:
                return "", 0, False, tag
        # 联络员已不存在（被删除）：退回默认 Agent，保证聊天不静默
    try:
        result = await engine.handle(text, session)
        return (result.reply or "").strip()[:MAX_TEXT], len(result.actions), not bool(result.error), "default"
    except Exception:
        return "", 0, False, "default"
