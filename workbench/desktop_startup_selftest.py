"""断网启动与本地会话回归。python -m workbench.desktop_startup_selftest"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pymysql
from fastapi.testclient import TestClient


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="wb-startup-") as home:
        for key in list(os.environ):
            if key.startswith(("WORKBENCH_", "OPENAI_")):
                del os.environ[key]
        os.environ.update(WORKBENCH_DATA_HOME=home, WORKBENCH_AUTOMATIONS="1",
                          WORKBENCH_DB_URL="mysql://test:private-test-password@127.0.0.1:1/wb")
        from workbench import config, dbio, desktop_startup, spaces

        original = config.db_config_path().read_bytes()
        with patch("pymysql.connect") as mysql, patch.object(spaces, "init_db", dbio.connection):
            assert not desktop_startup._open_remote()
            raw = dbio.connection().raw
            assert mysql.call_count == 1 and raw is mysql.return_value
            assert raw._read_timeout == raw._write_timeout == 180
            dbio.reset()

        refused = pymysql.OperationalError(2003, "refused")
        refused.original_exception = ConnectionRefusedError()
        with patch("pymysql.connect", side_effect=refused) as conn:
            with TestClient(desktop_startup.desktop_app()) as client:
                profile = client.get("/api/desktop/profile").json()
                assert profile["profile"] == config.profile_id() and profile["recovery"]
                page = client.get("/").text
                assert "使用本地工作台" in page and "private-test-password" not in page
                assert "服务器拒绝连接" in page and "端口 1 " in page
                headers = {"X-Workbench-Startup": re.search(r"'X-Workbench-Startup':'([^']+)'", page)[1]}
                path = "/api/desktop/connect/"
                assert client.post(path + "local").status_code == 403
                assert client.post(path + "retry", headers=headers).json()["ok"] is False
                assert conn.call_count == 2 and not config.settings.db_path.exists()
                assert conn.call_args.kwargs["read_timeout"] <= 5
                conn.side_effect = pymysql.OperationalError(1045, "denied")
                assert "账号" in client.post(path + "retry", headers=headers).json()["message"]
                with patch.object(spaces, "ensure", side_effect=sqlite3.OperationalError("busy")):
                    assert not client.post(path + "local", headers=headers).json()["ok"]
                    assert dbio.backend() == "mysql" and not config.settings.local_session
                with patch("workbench.ilink", create=True) as wx, patch("workbench.feishu_ws", create=True) as fs:
                    assert client.post(path + "local", headers=headers).json()["ok"]
                    wx.boot.assert_not_called()
                    fs.boot.assert_not_called()
                for route in ("/", "/people"):
                    assert "不会同步到 MySQL" in client.get(route).text
                assert client.get("/api/health").json()["db_backend"] == "sqlite"
                assert not client.get("/api/automations").json()["scheduler_enabled"]
                info = client.get("/api/database")
                assert info.json()["local_session"] and "private-test-password" not in info.text
                assert client.post("/api/database/config", json={"url": ""}).status_code == 409
                assert config.db_config_path().read_bytes() == original
                assert config.Settings().db_url == config.load_db_config()["url"] != ""
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(dbio.connection).result()
            config.settings.db_path = config.DATA_DIR / "second.db"
            dbio.reset()
            with patch.object(spaces, "init_db", wraps=spaces.init_db) as init:
                pool.submit(spaces.ensure).result()
                spaces.ensure()
                init.assert_called_once()
            second = pool.submit(dbio.connection).result()
            assert first.raw is None and second is not first
            assert "tasks" in second.tables()
        print("[PASS] 单次握手、重试、本地恢复、配置保留、跨线程换库和初始化复用")


if __name__ == "__main__":
    main()
