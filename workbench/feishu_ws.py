"""飞书长连接收消息（lark-oapi WebSocket 客户端）。

飞书开放平台「事件与回调」里选「使用长连接接收事件」时，飞书不再往工作台的
HTTP 回调地址推事件，而是由本机主动连飞书网关（WSS）维持一条长连接，事件
沿这条连接下发。本模块负责：

- 按 IM 配置（feishu.enabled + app_id + app_secret）自动建立/维护长连接；
- 收到 im.message.receive_v1 事件后转成与 HTTP 回调一致的 payload，入后台
  队列，由 imgateway.handle(..., verify_sign=False) 走完全相同的
  「回复规则 → Agent → 回原消息」链路（同时记录飞书推送目标，统一分发可用）；
- 保存配置时热重启连接；页面可查看状态/最近错误/已处理条数并手动重连。

不需要公网地址；Encrypt Key / Verification Token 只用于 HTTP 回调模式。
长连接建立后，双向消息都走开放平台应用身份（app_id + app_secret）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import queue
import threading
import time
from typing import Any

from workbench import imstore

_state: dict[str, Any] = {
    "app_id_masked": "",
    "last_error": "",
    "last_msg_error": "",
    "events": 0,
    "processed": 0,
    "last_event_at": 0.0,
    "started_at": 0.0,
    "connected_at": 0.0,
    "reconnects": 0,
}
_state_lock = threading.RLock()
_op_lock = threading.RLock()

_queue: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=200)
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()

_thread: threading.Thread | None = None
_loop: asyncio.AbstractEventLoop | None = None
_client: Any = None
_stop_evt: threading.Event | None = None
_sig: tuple[bool, str, str] | None = None
_gen = 0


def _mask(value: str) -> str:
    v = str(value or "")
    return (v[:6] + "***" + v[-4:]) if len(v) > 12 else ("***" if v else "")


def _set_error(msg: str, *, key: str = "last_error") -> None:
    msg = str(msg or "")[:300]
    with _state_lock:
        changed = _state.get(key) != msg
        _state[key] = msg
    if changed and msg:
        print(f"[workbench] 飞书长连接：{msg}", flush=True)


def _desired() -> tuple[bool, str, str]:
    """从 IM 配置读出期望状态：(启用且凭证齐全, app_id, app_secret)。"""
    try:
        cfg = imstore.im_get("feishu")
    except Exception:
        return False, "", ""
    app_id = str(cfg.get("app_id") or "").strip()
    secret = str(cfg.get("app_secret") or "").strip()
    active = bool(cfg.get("enabled") and app_id and secret)
    return active, app_id, secret


# ---------------------------------------------------------------------------
# 事件消费：lark 回调线程只入队，Agent 处理放到独立线程，避免阻塞心跳/ACK
# ---------------------------------------------------------------------------


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.is_alive():
            return
        _worker = threading.Thread(target=_worker_loop, name="wb-feishu-msg", daemon=True)
        _worker.start()


def _on_message(data: Any) -> None:
    """lark-oapi 消息事件回调（运行在 WS 事件循环里）：转换 + 入队后立刻返回。"""
    try:
        from lark_oapi.core.json import JSON as LarkJSON

        payload = json.loads(LarkJSON.marshal(data))
    except Exception as exc:
        _set_error(f"事件转换失败：{type(exc).__name__}: {exc}")
        return
    event = payload.get("event") if isinstance(payload, dict) else {}
    sender = event.get("sender") if isinstance(event, dict) and isinstance(event.get("sender"), dict) else {}
    # 应用/机器人自己发的消息不处理，防止自己回自己
    if str(sender.get("sender_type") or "") == "app":
        return
    with _state_lock:
        _state["events"] += 1
        _state["last_event_at"] = time.time()
    try:
        _queue.put_nowait(payload)
    except queue.Full:
        _set_error("消息队列已满，丢弃一条事件")


def _worker_loop() -> None:
    """逐条处理飞书消息：复用 imgateway.handle 的完整链路（独立事件循环）。"""
    while True:
        payload = _queue.get()
        try:
            from workbench import imgateway

            res = asyncio.run(imgateway.handle("feishu", payload, verify_sign=False))
            with _state_lock:
                _state["processed"] += 1
                _state["last_msg_error"] = ""
            why = str((res or {}).get("why") or "")
            if why and why not in ("duplicate", "unparsed"):
                _set_error(f"处理消息失败：{why}", key="last_msg_error")
            sent = (res or {}).get("sent") or {}
            if isinstance(sent, dict) and sent and not sent.get("ok") and sent.get("why"):
                _set_error(f"回复发送失败：{str(sent.get('why'))[:200]}", key="last_msg_error")
        except Exception as exc:
            _set_error(f"处理消息异常：{type(exc).__name__}: {exc}", key="last_msg_error")
        finally:
            try:
                _queue.task_done()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 长连接生命周期
# ---------------------------------------------------------------------------


async def _safe_disconnect(client: Any) -> None:
    try:
        await client._disconnect()
    except Exception:
        pass


def _run_client(app_id: str, secret: str, gen: int, evt: threading.Event) -> None:
    """长连接线程：建立 lark ws.Client 并常驻（SDK 自带自动重连）。"""
    global _loop, _client
    loop: asyncio.AbstractEventLoop | None = None
    try:
        import lark_oapi as lark
        from lark_oapi.ws import client as ws_mod

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def _loop_exception_handler(loop_: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
            # 主动断开/重启时 SDK 的接收循环会以 ConnectionClosed 收尾；
            # 这是预期内的正常关闭，不往控制台吐“Task exception was never retrieved”。
            exc = context.get("exception")
            if exc is not None and type(exc).__name__ in (
                "ConnectionClosed", "ConnectionClosedOK", "ConnectionClosedError",
            ):
                return
            loop_.default_exception_handler(context)

        loop.set_exception_handler(_loop_exception_handler)
        # lark-oapi 的 ws.Client 内部使用模块级 loop；同一进程只保留一条连接，
        # 重启前会先停掉旧线程，所以这里直接指向当前线程的新 loop。
        ws_mod.loop = loop

        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_on_message)
            .build()
        )
        client = lark.ws.Client(
            app_id,
            secret,
            event_handler=handler,
            log_level=lark.LogLevel.CRITICAL,
            auto_reconnect=True,
        )

        def _on_reconnecting() -> None:
            with _state_lock:
                _state["reconnects"] += 1

        def _on_reconnected() -> None:
            with _state_lock:
                _state["connected_at"] = time.time()
            _set_error("")

        client.on_reconnecting = _on_reconnecting
        client.on_reconnected = _on_reconnected

        with _state_lock:
            if gen != _gen or evt.is_set():
                return
            _loop, _client = loop, client

        async def _watcher() -> None:
            while not evt.is_set():
                await asyncio.sleep(0.2)
            await _safe_disconnect(client)
            try:
                loop.stop()
            except Exception:
                pass

        try:
            loop.create_task(_watcher())
        except Exception:
            pass

        if evt.is_set():
            return
        client.start()
    except Exception as exc:
        if gen == _gen and not evt.is_set():
            _set_error(f"长连接失败：{type(exc).__name__}: {exc}")
    finally:
        if loop is not None:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass
        with _state_lock:
            if gen == _gen:
                _loop = None
                _client = None


def _stop_connection() -> None:
    """停掉当前长连接线程（先断开连接、再停 loop，最后 join）。"""
    global _thread, _loop, _client, _stop_evt, _gen
    with _state_lock:
        _gen += 1
        t, loop, client, evt = _thread, _loop, _client, _stop_evt
    if evt is not None:
        evt.set()
    if client is not None:
        try:
            client._auto_reconnect = False
        except Exception:
            pass
    if loop is not None:
        def _shutdown() -> None:
            try:
                if client is not None and getattr(client, "_conn", None) is not None:
                    asyncio.ensure_future(_safe_disconnect(client))
            except Exception:
                pass
            try:
                loop.call_later(0.3, loop.stop)
            except Exception:
                pass

        try:
            if loop.is_running():
                loop.call_soon_threadsafe(_shutdown)
        except Exception:
            pass
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=3.0)
    with _state_lock:
        if _thread is t:
            _thread = None
        if _loop is loop:
            _loop = None
        if _client is client:
            _client = None
        if _stop_evt is evt:
            _stop_evt = None


def sync(force: bool = False) -> dict[str, Any]:
    """按当前配置对齐长连接：需要则启动，配置变了/停用则断开。

    force=True 强制重连（保存配置、页面点「重连」时用）；force=False 时若同一
    份配置已经尝试过且线程已退出（例如凭证错误），不自动反复重试。
    """
    global _sig, _thread, _stop_evt
    active, app_id, secret = _desired()
    secret_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12] if secret else ""
    sig = (active, app_id, secret_hash)
    with _op_lock:
        if not force and sig == _sig:
            return status()
        _stop_connection()
        _sig = sig
        with _state_lock:
            _state["app_id_masked"] = _mask(app_id) if active else ""
            _state["last_error"] = ""
            _state["last_msg_error"] = ""
            _state["started_at"] = time.time() if active else 0.0
            _state["connected_at"] = 0.0
        if active:
            _ensure_worker()
            evt = threading.Event()
            gen = _gen
            t = threading.Thread(
                target=_run_client,
                args=(app_id, secret, gen, evt),
                name="wb-feishu-ws",
                daemon=True,
            )
            with _state_lock:
                _thread, _stop_evt = t, evt
            t.start()
    return status()


def boot() -> None:
    """服务启动时调用：配置齐全则恢复长连接。"""
    try:
        sync()
    except Exception as exc:
        print(f"[workbench] 飞书长连接启动跳过：{exc}", flush=True)


def shutdown() -> None:
    """停止长连接（测试/收尾用）。"""
    with _op_lock:
        global _sig
        _sig = None
        _stop_connection()


def status() -> dict[str, Any]:
    with _state_lock:
        out: dict[str, Any] = {
            "app_id_masked": _state.get("app_id_masked", ""),
            "last_error": _state.get("last_error", ""),
            "last_msg_error": _state.get("last_msg_error", ""),
            "events": int(_state.get("events") or 0),
            "processed": int(_state.get("processed") or 0),
            "last_event_at": float(_state.get("last_event_at") or 0),
            "started_at": float(_state.get("started_at") or 0),
            "connected_at": float(_state.get("connected_at") or 0),
            "reconnects": int(_state.get("reconnects") or 0),
            "queue": _queue.qsize(),
        }
        t, c = _thread, _client
    alive = bool(t is not None and t.is_alive())
    connected = bool(alive and c is not None and getattr(c, "_conn", None) is not None)
    if connected and not out["connected_at"]:
        with _state_lock:
            _state["connected_at"] = time.time()
            out["connected_at"] = _state["connected_at"]
    out["running"] = alive
    out["connected"] = connected
    return out
