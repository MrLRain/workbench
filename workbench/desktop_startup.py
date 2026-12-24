"""在工具运行时读取工作空间之前处理桌面端的 MySQL 连接故障。"""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from workbench import __version__, dbio, spaces
from workbench.config import PACKAGE_ROOT, profile_id, settings


def _open_remote() -> str:
    import pymysql

    try:
        spaces.ensure()
        return ""
    except (pymysql.MySQLError, OSError, ValueError) as exc:
        dbio.reset()
        code = exc.args[0] if isinstance(exc, pymysql.MySQLError) and exc.args else None
        print(f"[workbench] MySQL 启动连接失败 ({type(exc).__name__}, {code})", flush=True)
        if code in (1044, 1045, 1130, 1142):
            return "MySQL 拒绝了访问，请检查账号、权限和允许连接的地址。"
        if isinstance(getattr(exc, "original_exception", None), ConnectionRefusedError):
            return f"服务器拒绝连接。请检查 MySQL 服务是否已启动，以及端口 {dbio.mysql_conf()['port']} 是否可用。"
        if code in (2002, 2003, 2006, 2013) or isinstance(exc, OSError):
            return "请检查网络、MySQL 服务和端口，恢复后重新连接。"
        return "请检查数据库配置和 MySQL 服务状态，再重新连接。"


def desktop_app() -> Any:
    # web 导入时会初始化工具、数据库和消息通道。连接失败时暂不导入，
    # 用户做出选择前不打开本地库，也不触发任何定时任务。
    if dbio.backend() == "mysql":
        problem = _open_remote()
        if problem:
            return _recovery(problem)
    from workbench.web import app

    return app


def _recovery(problem: str) -> Any:
    recovery = FastAPI(openapi_url=None)
    token = secrets.token_urlsafe(24)
    page = (PACKAGE_ROOT / "static" / "db-recovery.html").read_text(encoding="utf-8")
    lock = asyncio.Lock()
    ready = None

    @recovery.get("/api/desktop/profile")
    async def profile():
        return {"service": "workbench", "profile": profile_id(), "version": __version__,
                "recovery": True}

    @recovery.get("/")
    async def index():
        return HTMLResponse(page.replace("__TOKEN__", token).replace("__PROBLEM__", problem),
                            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    def load(local: bool):
        if not local:
            error = _open_remote()
            if error:
                return None, error
        else:
            # 只切换当前进程，db_config.json 仍指向原来的 MySQL。
            original = settings.db_url
            dbio.reset()
            settings.db_url = ""
            try:
                spaces.ensure()
            except (sqlite3.Error, OSError) as exc:
                settings.db_url = original
                dbio.reset()
                print(f"[workbench] 本地库初始化失败 ({type(exc).__name__})", flush=True)
                return None, "本地库无法打开，请检查文件权限、磁盘空间，或重新连接 MySQL。"
            settings.local_session = True
            settings.automations_enabled = False
        from workbench.web import app

        return app, ""

    @recovery.post("/api/desktop/connect/{mode}")
    async def connect(mode: str, request: Request):
        nonlocal ready, problem
        if request.headers.get("x-workbench-startup") != token:
            raise HTTPException(403)
        if mode not in ("retry", "local"):
            raise HTTPException(400)
        async with lock:
            if ready is None:
                ready, problem = await asyncio.to_thread(load, mode == "local")
            return {"ok": ready is not None, "message": problem}

    # 在同一回环地址交给完整应用，不在运行中切换工作台库或复用旧连接。
    async def dispatch(scope, receive, send):
        await (ready or recovery)(scope, receive, send)

    return dispatch
