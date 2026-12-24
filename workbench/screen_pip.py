"""电脑操作实时画中画的帧存与抓帧线程。

隐私边界（写在这里，别在别处找）：
- 只在 computer 操作执行期间抓帧，操作结束 / 超时即停；
- 帧**只存内存**（最新一帧/键），不落盘、不写历史、不进审计、不进任何导出；
- 未授予「屏幕录制」权限时抓不到画面，面板降级为授权指引。

抓帧原语在 mac_control.screen_capture_jpeg（Quartz + AppKit，只读、不抢焦点）。
"""

from __future__ import annotations

import base64
import threading
import time
from typing import Any, Callable

from workbench.config import settings
from workbench import mac_control

# 抓帧节奏与生命周期
FRAME_INTERVAL = 0.5          # 抓帧间隔（秒）
FRAME_TTL = 6.0               # 超过这个秒数没有新帧，前端自动收起

_FRAMES: dict[str, dict[str, Any]] = {}
_STOPS: dict[str, threading.Event] = {}
_PIP_LOCK = threading.Lock()


def enabled() -> bool:
    """画中画总开关（WORKBENCH_COMPUTER_PIP，默认开；0 = 不抓帧不提供画面）。"""
    return settings.computer_pip


def start(key: str, label: Callable[[], str] | None = None) -> None:
    """电脑操作开始：开启后台抓帧线程（已开启则跳过）。"""
    if not settings.computer_pip or not mac_control.screen_capture_permitted():
        return
    with _PIP_LOCK:
        if key in _STOPS:
            return
        stop = threading.Event()
        _STOPS[key] = stop
    threading.Thread(target=_loop, args=(key, label, stop),
                     name=f"wb-pip-{key}", daemon=True).start()


def stop(key: str) -> None:
    """电脑操作结束：停抓帧。最后一帧保留在 store 里供面板收尾显示。"""
    with _PIP_LOCK:
        stop = _STOPS.pop(key, None)
    if stop:
        stop.set()


def stop_all() -> None:
    with _PIP_LOCK:
        stops = list(_STOPS.values())
        _STOPS.clear()
    for stop in stops:
        stop.set()


def label_of(key: str) -> str:
    return (_FRAMES.get(key) or {}).get("step", "")


def _loop(key: str, label: Callable[[], str] | None, stop: threading.Event) -> None:
    while not stop.is_set():
        _grab(key, label)
        stop.wait(FRAME_INTERVAL)
    _grab(key, label)  # 收尾再抓一帧，面板能看到最终状态


def _grab(key: str, label: Callable[[], str] | None) -> None:
    try:
        permitted = mac_control.screen_capture_permitted()
        frame: dict[str, Any] = {
            "ts": time.time(),
            "step": (label() if label else ""),
            "permitted": permitted,
            "jpeg_b64": "",
        }
        if permitted:
            jpeg = mac_control.screen_capture_jpeg()
            if jpeg:
                frame["jpeg_b64"] = base64.b64encode(jpeg).decode("ascii")
        with _PIP_LOCK:
            _FRAMES[key] = frame
    except Exception:
        pass  # 抓帧失败绝不能影响正在执行的电脑操作


def latest_frame() -> dict[str, Any] | None:
    """所有活跃会话里最新的一帧（PiP 端点读取；无帧返回 None）。"""
    with _PIP_LOCK:
        frames = [f for f in _FRAMES.values()
                  if time.time() - f.get("ts", 0) <= FRAME_TTL + 5]
    if not frames:
        return None
    return max(frames, key=lambda f: f.get("ts", 0))
