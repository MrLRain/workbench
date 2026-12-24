"""安装后自检：把「能不能用」压成一份可复制的结构化报告。"""

from __future__ import annotations

import importlib
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

from workbench import dsh, models, spaces
from workbench.config import DATA_DIR, PROJECT_ROOT, PACKAGE_ROOT, settings
from workbench.db import connection


def _item(name: str, ok: bool, detail: str, *, fix: str = "", level: str = "") -> dict[str, Any]:
    return {
        "name": name,
        "ok": bool(ok),
        "level": level or ("ok" if ok else "error"),
        "detail": str(detail)[:500],
        "fix": fix,
    }


def _dependency(name: str, module: str, *, required: bool = True) -> dict[str, Any]:
    try:
        mod = importlib.import_module(module)
        version = str(getattr(mod, "__version__", "") or "已安装")
        return _item(name, True, version)
    except Exception as exc:
        return _item(
            name, not required, f"{type(exc).__name__}: {exc}",
            fix=f"pip install -r requirements-cli.txt（{name} 为必需项）" if required else "可选依赖，缺失不影响核心功能",
            level="warn" if not required else "error",
        )


def _writable(path: Path) -> tuple[bool, str]:
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".wbdoctor-", delete=True):
            pass
        return True, str(path)
    except Exception as exc:
        return False, f"{path}: {type(exc).__name__}: {exc}"


def run_checks() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    checks.append(_item(
        "Python 版本", sys.version_info >= (3, 10),
        f"{sys.version.split()[0]}（{sys.executable}）",
        fix="Workbench 需要 Python 3.10+",
    ))

    for name, module, required in (
        ("FastAPI", "fastapi", True),
        ("uvicorn", "uvicorn", True),
        ("python-dotenv", "dotenv", True),
        ("OpenHarness", "openharness", True),
        ("PyMySQL", "pymysql", False),
        ("pypdf", "pypdf", False),
    ):
        checks.append(_dependency(name, module, required=required))

    ok, detail = _writable(DATA_DIR)
    checks.append(_item("数据目录可写", ok, detail, fix=f"检查权限或设置 WORKBENCH_DATA_HOME：{detail}"))

    try:
        row = connection().execute("SELECT 1 AS ok").fetchone()
        db_ok = bool(row and int(row["ok"]) == 1)
        db_detail = settings.db_url.split("@")[-1] if "@" in settings.db_url else settings.db_url
    except Exception as exc:
        db_ok, db_detail = False, f"{type(exc).__name__}: {exc}"
    checks.append(_item("数据库连接", db_ok, db_detail or "SQLite 本地库", fix="检查 WORKBENCH_DB_URL 与数据库连通性"))

    try:
        space = spaces.active_space()
        root = Path(spaces.space_root(space.get("id")))
        space_ok = root.is_dir()
        space_detail = f"{space.get('name')} → {root}"
    except Exception as exc:
        space_ok, space_detail = False, f"{type(exc).__name__}: {exc}"
    checks.append(_item("活动代码空间", space_ok, space_detail,
                        fix="用 wb code add <目录> 注册代码空间，或检查 WORKBENCH_CODE_ROOT"))

    host = getattr(settings, "host", "127.0.0.1")
    port = int(getattr(settings, "port", 8787))
    sock = socket.socket()
    try:
        sock.settimeout(0.5)
        sock.bind((host, port))
        port_ok, port_detail = True, f"{host}:{port} 可用"
    except OSError as exc:
        port_ok, port_detail = False, f"{host}:{port} 已被占用（{exc}）"
    finally:
        sock.close()
    checks.append(_item("Web 端口", port_ok, port_detail,
                        fix=f"设置 WORKBENCH_PORT 换端口；如果只是服务已在跑，这条可忽略",
                        level="warn" if not port_ok else "ok"))

    try:
        models_list = models.list_models(mask=True)
        checks.append(_item("模型台账", True,
                            f"{len(models_list)} 个模型 · 门户总闸 {'开' if models.llm_allowed() else '关（离线规则路径可用）'}"))
    except Exception as exc:
        checks.append(_item("模型台账", False, str(exc), level="warn", fix="模型不可用不影响离线规则路径"))

    dsh_status = dsh.status()
    checks.append(_item(
        "DSH CLI", dsh_status["dsh_cli"],
        "已找到" if dsh_status["dsh_cli"] else dsh_status["install_hint"],
        level="ok" if dsh_status["dsh_cli"] else "warn",
        fix="只影响插件中心「一键复制命令」后能否直接执行",
    ))

    py_cmd = "python" if shutil.which("python") else ("python3" if shutil.which("python3") else "")
    checks.append(_item(
        "Python 命令", bool(py_cmd),
        py_cmd or "未找到 python / python3",
        fix="macOS 常见只有 python3；Workbench 已同时支持两者",
        level="ok" if py_cmd else "error",
    ))

    errors = sum(1 for c in checks if c["level"] == "error")
    warns = sum(1 for c in checks if c["level"] == "warn")
    return {
        "ok": errors == 0,
        "errors": errors,
        "warnings": warns,
        "checks": checks,
        "paths": {
            "project_root": str(PROJECT_ROOT),
            "package_root": str(PACKAGE_ROOT),
            "data_dir": str(DATA_DIR),
            "data_home_env": os.getenv("WORKBENCH_DATA_HOME", ""),
        },
    }


def format_report(report: dict[str, Any]) -> str:
    lines = [
        "Workbench 自检 " + ("通过" if report["ok"] else "未通过"),
        f"错误 {report['errors']} · 警告 {report['warnings']}",
        "",
    ]
    for check in report["checks"]:
        mark = {"ok": "OK", "warn": "!", "error": "X"}.get(check["level"], "?")
        lines.append(f"[{mark}] {check['name']}：{check['detail']}")
        if not check["ok"] and check["fix"]:
            lines.append(f"      建议：{check['fix']}")
    lines += ["", "路径："]
    for key, value in report["paths"].items():
        lines.append(f"  {key}: {value}")
    return "\n".join(lines)
