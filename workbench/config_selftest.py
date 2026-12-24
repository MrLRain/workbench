"""跨进程配置回归测试。运行 python -m workbench.config_selftest，仅用临时目录。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


def _check(stage: str, root: Path) -> None:
    if stage == "desktop":
        sys.frozen = True
        os.environ["WORKBENCH_HOME"] = str(root / "desktop")

    from fastapi.testclient import TestClient
    from workbench import config, desktop, imstore, models, notify
    from workbench.web import app

    assert config.DATA_DIR == root / "desktop" / "data"
    assert config.settings.db_url == ""
    external = "sqlite:///" + str(root / "external.db")
    with TestClient(app) as client:
        def post(url, **payload):
            response = client.post(url, json=payload)
            response.raise_for_status()
            return response.json()

        if stage == "source":
            post("/api/models", key="sample", model="offline", api_key="test-key", is_default=True)
            post("/api/models/waves", wave="exec", key="sample")
            post("/api/models/llm-allowed", enabled=True)
            post("/api/database/config", external_url=external)
            imstore.im_update("feishu", {"app_id": "demo", "enabled": False})
            notify.set_settings({"sound": False})
            post("/api/ui/prefs", theme="forest")
            post("/api/ui/prefs", mode="dark")
            (root / "profile").write_text(config.profile_id())

        assert (root / "profile").read_text() == config.profile_id()
        assert config.load_db_config()["external_url"] == external
        if stage != "source":
            assert config.settings.external_db_url == external
        assert models.resolve()["key"] == "sample" and models.llm_allowed()
        assert models.wave_map() == {"exec": "sample"}
        assert models.get_model("sample")["api_key"] == "test-key"
        assert "test-key" not in client.get("/api/models").text
        assert imstore.im_get("feishu")["app_id"] == "demo"
        assert not notify.get_settings()["sound"]
        theme = "rose" if stage == "reopen" else "forest"
        assert client.get("/api/ui/prefs").json() == {"theme": theme, "mode": "dark"}
        assert f'window.__WB_UI_PREFS__={{"theme": "{theme}", "mode": "dark"}}' in client.get("/").text
        if stage == "desktop":
            post("/api/ui/prefs", theme="rose")

        # 模拟端口已有服务。只允许复用相同配置，拒绝异目录及旧版服务。
        response = client.get("/api/desktop/profile")
        with patch("workbench.desktop.http.client.HTTPConnection") as conn:
            reply = conn.return_value.getresponse.return_value
            reply.status, reply.read.return_value = response.status_code, response.content
            assert desktop._same_profile(8787)
            with patch.dict(os.environ, WORKBENCH_MODEL_CONFIG="other.json"):
                assert models.config_path() == config.PROJECT_ROOT / "other.json"
                assert not desktop._same_profile(8787)
            reply.status = 404
            assert not desktop._same_profile(8787)
    print(f"[PASS] {stage}")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="wb-config-") as tmp:
        root = Path(tmp).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WORKBENCH_", "OPENAI_"))}
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
        env["WORKBENCH_HABITS_CRON"] = "0"
        for stage in ("source", "desktop", "reopen"):
            cwd = root / ("cwd-" + stage)
            cwd.mkdir()
            (cwd / ".env").write_text("WORKBENCH_DATA_DIR=wrong\n")
            if stage != "desktop":
                home = root / "source"
                home.mkdir(exist_ok=True)
                (home / ".env").write_text("WORKBENCH_DATA_DIR=../desktop/data\n")
                env["WORKBENCH_DATA_HOME"] = str(home)
            else:
                env.pop("WORKBENCH_DATA_HOME")
            subprocess.run(
                [sys.executable, "-m", "workbench.config_selftest", stage, str(root)],
                cwd=cwd, env=env, check=True,
            )


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    else:
        _check(sys.argv[1], Path(sys.argv[2]))
