"""Workbench 独立 exe 的启动入口。

冻结模式下没有控制台，所有 print / traceback 都落到 exe 同级的
``workbench.log``；启动失败时再弹一个原生错误框，避免双击后“什么都没发生”。
可写数据（数据库、备份、导出、日志）也统一放在 exe 同级目录。
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path


def _app_home() -> Path:
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            # .app 包内（尤其从 dmg 直接启动时）不可写，数据落用户侧
            home = Path.home() / "Library" / "Application Support" / "Workbench"
            home.mkdir(parents=True, exist_ok=True)
            return home
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _prepare() -> Path:
    home = _app_home()
    # config.py 在冻结模式用这个变量定位 .env / data / workspace
    os.environ["WORKBENCH_HOME"] = str(home)
    try:
        os.chdir(home)
    except OSError:
        pass
    if getattr(sys, "frozen", False):
        try:
            log = open(home / "workbench.log", "a", encoding="utf-8", buffering=1)
            sys.stdout = log
            sys.stderr = log
        except OSError:
            pass
    return home


def _alert(text: str) -> None:
    if sys.platform == "darwin":
        try:
            import subprocess

            safe = text[:1200].replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display alert "Workbench 启动失败" message "{safe}" as critical'],
                timeout=60,
                check=False,
            )
        except Exception:
            pass
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text[:1200], "Workbench 启动失败", 0x10)
    except Exception:
        pass


def _diag() -> None:
    """无窗口自检：只起一次本地服务，验证冻结包能加载全部模块。"""
    from workbench.desktop import _start_server, _wait_port

    port = int(os.getenv("WORKBENCH_EXE_DIAG_PORT", "8899"))
    import webview
    from webview import _version

    if sys.platform == "darwin":
        from webview.platforms import cocoa  # noqa: F401
        import Quartz
        from workbench import mac_control

        # 只核对框架加载，不读取屏幕、不发送事件、也不申请权限。
        print(f"[diag] mac controls ok, accessibility={mac_control._ax().AXIsProcessTrusted()}, "
              f"keyboard={callable(Quartz.CGEventPostToPid)}", flush=True)
    else:
        from webview.platforms import edgechromium, winforms  # noqa: F401

    print(f"[diag] webview={getattr(_version, '__version__', 'unknown')}", flush=True)
    server, thread = _start_server(port)
    if not _wait_port(port):
        raise SystemExit(f"[diag] 本地服务启动失败，端口 {port}")
    print(f"[diag] server ok http://127.0.0.1:{port}", flush=True)
    server.should_exit = True
    thread.join(timeout=5)


def main() -> None:
    _prepare()
    try:
        if os.getenv("WORKBENCH_EXE_DIAG") == "1":
            _diag()
            return
        from workbench.desktop import main as desktop_main

        desktop_main()
    except SystemExit as exc:
        if exc.code:
            _alert(str(exc.code))
            raise
    except BaseException:
        text = traceback.format_exc()
        try:
            print(text, file=sys.stderr, flush=True)
        except Exception:
            pass
        _alert(text)
        raise


if __name__ == "__main__":
    main()
