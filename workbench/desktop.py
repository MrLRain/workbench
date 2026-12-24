"""Workbench 桌面端：本地服务 + 原生 WebView 窗口。

只复用 8787 端口上使用同一套配置的服务；没有就自己起一个 uvicorn 线程，
再打开一个没有浏览器地址栏/标签页的原生窗口。关闭窗口时，如果服务是
本进程启动的，会一并停下来。
"""

from __future__ import annotations

import argparse
import http.client
import json
import socket
import threading
import time
from typing import Any

from workbench import __version__
from workbench.config import DATA_DIR, profile_id, settings


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _same_profile(port: int) -> bool:
    # 直接访问回环地址，不使用系统代理或跟随重定向。
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/api/desktop/profile")
        response = conn.getresponse()
        if response.status != 200:
            return False
        info = json.loads(response.read(1024))
        return (isinstance(info, dict) and info.get("service") == "workbench"
                and info.get("version") == __version__ and info.get("profile") == profile_id())
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        conn.close()


def _wait_port(port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _same_profile(port):
            return True
        time.sleep(0.2)
    return False


def _start_server(port: int) -> tuple[Any, threading.Thread]:
    import uvicorn

    # 冻结版不能靠 uvicorn 再按字符串 import 一次；直接把 app 对象交给它。
    from workbench.desktop_startup import desktop_app

    config = uvicorn.Config(
        desktop_app(),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
    config.install_signal_handlers = False
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="wb-desktop-server", daemon=True)
    thread.start()
    return server, thread


class _DesktopApi:
    """页面经 ``window.pywebview.api`` 调用的原生能力。

    专注模式和本机电脑操作。电脑操作不能从 Web API 或消息通道调用。
    """

    def __init__(self, origin: str) -> None:
        self._origin = origin
        self._window: Any = None
        self._full = False

    def _bind(self, window: Any) -> None:
        self._window = window

    def computer_run(self, message: str, use_model: bool | None = None) -> str:
        from workbench.computer import run

        return run(self._window, self._origin, message, use_model)

    def computer_run_report(self, message: str) -> dict:
        """只将本次已确认的动作回传给发起调用的本机主窗口。"""
        from workbench.computer import run

        steps = []
        reply = run(self._window, self._origin, message, activity=steps)
        return {"reply": reply, "steps": steps}

    def toggle_fullscreen(self, on: bool = True) -> bool:
        """把窗口设成全屏 / 退出全屏，返回现在的状态。

        pywebview 只有「切换」没有「设成某个状态」，所以自己记着当前状态：
        目标和现状一致就不动，免得页面重复调用时来回闪。
        """
        win = self._window
        if win is None:
            return False
        if bool(on) != self._full:
            win.toggle_fullscreen()
            self._full = bool(on)
        return self._full


def run(port: int = 0, *, attach_only: bool = False) -> None:
    try:
        import webview
    except ImportError as exc:
        raise SystemExit(
            "桌面端缺少 pywebview。先执行：.venv\\Scripts\\python.exe -m pip install -r requirements.txt"
        ) from exc

    port = int(port or settings.port or 8787)
    url = f"http://127.0.0.1:{port}"
    owned = False
    server: Any = None
    thread: threading.Thread | None = None
    print(f"Workbench 桌面端：数据目录 {DATA_DIR}")

    if not _port_open(port):
        if attach_only:
            raise SystemExit(f"端口 {port} 上没有正在运行的 Workbench，请先执行 wb.cmd serve")
        print(f"Workbench 桌面端：正在启动本地服务 {url}")
        server, thread = _start_server(port)
        owned = True
        if not _wait_port(port):
            raise SystemExit(f"本地服务未能在 15 秒内启动，请用 wb.cmd serve 查看错误")
    elif _same_profile(port):
        print(f"Workbench 桌面端：复用已有服务 {url}")
    else:
        raise SystemExit(
            f"端口 {port} 已被占用，已有服务的版本或配置与当前工作台不匹配。\n"
            f"数据目录：{DATA_DIR}\n请退出旧服务后重新打开，或设置 WORKBENCH_PORT。"
        )

    api = _DesktopApi(url)
    window = webview.create_window(
        "Workbench 工作台",
        url,
        width=1440,
        height=900,
        min_size=(1024, 640),
        background_color="#ffffff",
        js_api=api,
    )
    api._bind(window)
    # private_mode=False：保留 webview 本地存储（主题 / 折叠状态等），否则每次打开都被清空
    storage_dir = DATA_DIR / "webview"
    try:
        storage_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        webview.start(private_mode=False, storage_path=str(storage_dir))
    finally:
        if owned and server is not None:
            server.should_exit = True
            if thread is not None:
                thread.join(timeout=5)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="wb-desktop", description="Workbench 桌面端")
    parser.add_argument("--port", type=int, default=0, help="本地服务端口，默认 8787")
    parser.add_argument(
        "--attach-only", action="store_true", help="只连接已有服务，端口没人监听时直接报错"
    )
    args = parser.parse_args(argv)
    run(args.port, attach_only=args.attach_only)


if __name__ == "__main__":
    main()
