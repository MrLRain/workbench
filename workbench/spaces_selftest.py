"""代码空间自测：临时库 + 临时目录，全程离线。

    python -m workbench.spaces_selftest
    wb.cmd code selftest

覆盖：空间注册 / 切换 / 删除、索引隔离（同名文件不串）、路径越界拒绝、
写文件 / 补丁 / 回滚、删除进回收站并恢复、敏感文件拦截、命令白名单。
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from workbench import codebase, codewrite, spaces
from workbench import db as db_module
from workbench.config import settings
from workbench.db import connection, index_connection, kv_get, transaction


def run() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    old_db, old_root = settings.db_path, settings.code_root
    old_url = settings.db_url
    old_index = settings.index_db_path
    # macOS 临时目录在 /private/var 下会被 validate_root 判成系统目录，放到项目目录里。
    tmp = Path(tempfile.mkdtemp(prefix="wb-spaces-", dir=Path.cwd()))
    try:
        settings.db_path = tmp / "test.db"
        settings.code_root = tmp / "default"
        settings.code_root.mkdir(parents=True, exist_ok=True)
        settings.db_url = ""  # 自测固定走临时 SQLite，不碰线上库
        settings.index_db_path = tmp / "index.db"  # 索引库也隔离，避免串生产空间号
        db_module.dbio.reset()
        spaces.ensure()

        base = spaces.active_space()
        check("初始化后有默认空间", base["name"] == "默认空间" and base["exists"], base["root"])

        # 记录指向一个不存在的空间：应静默回退到当前 active，而不是报错
        with transaction() as tx:
            tx.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (spaces.LAST_KEY, "9999"),
            )
        check(
            "上次空间记录失效时回退",
            spaces.active_space()["id"] == base["id"],
            str(spaces.active_space()["id"]),
        )

        a_dir, b_dir = tmp / "space-a", tmp / "space-b"
        a_dir.mkdir()
        b_dir.mkdir()
        (a_dir / "common.py").write_text(
            "NAME = 'alpha'\nALPHA_ONLY_MARKER = 1\n", encoding="utf-8"
        )
        (b_dir / "common.py").write_text(
            "NAME = 'beta'\nBETA_ONLY_MARKER = 2\n", encoding="utf-8"
        )

        a = spaces.create_space("空间A", a_dir, activate=True)
        b = spaces.create_space("空间B", b_dir, activate=True)
        check("两个空间都注册成功", len(spaces.list_spaces()) == 3, str(len(spaces.list_spaces())))

        ra = codebase.index_codebase(True, a["id"])
        rb = codebase.index_codebase(True, b["id"])
        check("A 只索引自己的文件", ra["indexed_files"] == 1, str(ra["indexed_files"]))
        check("B 只索引自己的文件", rb["indexed_files"] == 1, str(rb["indexed_files"]))

        text_a = codebase.read_file("common.py", ws=a["id"])["raw"]
        text_b = codebase.read_file("common.py", ws=b["id"])["raw"]
        check("同名文件内容互不串", "alpha" in text_a and "beta" in text_b, text_a.splitlines()[0])
        check(
            "grep 按空间隔离",
            bool(codebase.grep("ALPHA_ONLY_MARKER", ws=a["id"]))
            and not codebase.grep("ALPHA_ONLY_MARKER", ws=b["id"]),
        )
        check(
            "检索命中本空间文件",
            any(h["path"] == "common.py" for h in codebase.search("ALPHA_ONLY_MARKER", ws=a["id"])),
        )

        prev = codebase.preview_file("common.py", ws=a["id"])
        check(
            "预览返回整文件内容",
            prev["total_lines"] == 2 and prev["ext"] == "py" and "alpha" in prev["raw"],
            str(prev["total_lines"]),
        )
        (a_dir / "big.md").write_text("# 标题\n" + "line\n" * 260, encoding="utf-8")
        prev_big = codebase.preview_file("big.md", ws=a["id"])
        read_big = codebase.read_file("big.md", ws=a["id"])["raw"]
        check(
            "预览返回整篇，read_file 仍按上下文截断",
            prev_big["total_lines"] > 200
            and len(read_big.splitlines()) < prev_big["total_lines"],
            f"{prev_big['total_lines']} vs {len(read_big.splitlines())}",
        )
        try:
            (a_dir / "bin.dat").write_bytes(b"\x00\x01\x02")
            codebase.preview_file("bin.dat", ws=a["id"])
            check("二进制文件拒绝预览", False)
        except ValueError:
            check("二进制文件拒绝预览", True)
        try:
            codebase.preview_file("../escape.txt", ws=a["id"])
            check("预览越界路径被拒绝", False)
        except codebase.PathDenied:
            check("预览越界路径被拒绝", True)

        try:
            codebase.safe_path("../escape.txt", a["id"])
            check("越界路径被拒绝", False)
        except codebase.PathDenied:
            check("越界路径被拒绝", True)

        w = codewrite.write_file("new.py", "def f():\n    return 1\n", ws=a["id"])
        check("写文件成功并建索引", (a_dir / "new.py").is_file() and w["chunks"] == 1, str(w["chunks"]))
        check("写后可检索", any(
            h["path"] == "new.py" for h in codebase.search("return 1", ws=a["id"])
        ))

        p = codewrite.patch_file("new.py", "return 1", "return 2", ws=a["id"])
        check("补丁生效", "return 2" in (a_dir / "new.py").read_text(encoding="utf-8"))
        codewrite.revert(p["id"])
        check("补丁可回滚", "return 1" in (a_dir / "new.py").read_text(encoding="utf-8"))

        try:
            codewrite.write_file("multi.py", "value = 1\nvalue = 2\n", ws=a["id"])
            codewrite.patch_file("multi.py", "value", "x", ws=a["id"])
            check("短片段多处匹配应拒绝", False)
        except codewrite.CodeWriteError:
            check("短片段多处匹配应拒绝", True)
        coded_multi = codewrite.patch_file(
            "multi.py", "value", "x", ws=a["id"], replace_all=True
        )
        check("replace_all 可替换多处", coded_multi["replacements"] == 2,
              str(coded_multi["replacements"]))

        d = codewrite.delete_path("new.py", ws=a["id"])
        check("删除是移入回收区", not (a_dir / "new.py").exists() and bool(d["backup"]))
        codewrite.revert(d["id"])
        check("删除可恢复", (a_dir / "new.py").is_file())

        try:
            codewrite.write_file(".env", "SECRET=1", ws=a["id"])
            check("敏感文件被拦截", False)
        except codewrite.CodeWriteError:
            check("敏感文件被拦截", True)

        try:
            codewrite.write_file("../../../escape.txt", "x", ws=a["id"])
            check("写越界被拦截", False)
        except (codewrite.CodeWriteError, codebase.PathDenied):
            check("写越界被拦截", True)

        r = codewrite.run_command("python -m compileall -q .", ws=a["id"])
        check("白名单命令可执行", r["ok"], f"rc={r['returncode']}")
        try:
            codewrite.run_command("rm -rf .", ws=a["id"])
            check("非白名单命令被拒绝", False)
        except codewrite.CodeWriteError:
            check("非白名单命令被拒绝", True)

        spaces.activate_space(b["id"])
        check("切换空间生效", spaces.active_space()["id"] == b["id"])

        # 「上次操作的空间」：显式落库，且能盖过被改动的 is_active
        spaces.activate_space(a["id"])
        check(
            "切换后记录上次空间",
            spaces.last_space_info()["id"] == a["id"],
            str(spaces.last_space_info()),
        )
        check(
            "last_space_id 已落库",
            kv_get(spaces.LAST_KEY, "") == str(a["id"]),
            kv_get(spaces.LAST_KEY, ""),
        )
        with transaction() as tx:
            tx.execute("UPDATE workspaces SET is_active=0")
            tx.execute("UPDATE workspaces SET is_active=1 WHERE id=?", (base["id"],))
        check(
            "is_active 被外部改动后仍回到上次空间",
            spaces.active_space()["id"] == a["id"],
            str(spaces.active_space()["id"]),
        )
        db_module.init_db()  # 模拟重启：启动时应按 last_space_id 校正 is_active
        spaces._active_cache = None  # 清掉进程内缓存，确认落库状态真的正确
        check(
            "重启后默认仍是上次空间",
            spaces.active_space()["id"] == a["id"],
            str(spaces.active_space()["id"]),
        )
        check(
            "列表里的当前标记与上次空间一致",
            next(s["id"] for s in spaces.list_spaces() if s["active"]) == a["id"],
            str([(s["id"], s["active"]) for s in spaces.list_spaces()]),
        )

        rows = index_connection().execute(
            "SELECT COUNT(*) AS n FROM code_chunks WHERE ws_id=?", (a["id"],)
        ).fetchone()
        spaces.delete_space(a["id"])
        left = index_connection().execute(
            "SELECT COUNT(*) AS n FROM code_chunks WHERE ws_id=?", (a["id"],)
        ).fetchone()
        check("删除空间清掉它的索引", rows["n"] > 0 and left["n"] == 0, f"{rows['n']}→{left['n']}")
        check(
            "删除上次空间后记录自动转移",
            spaces.last_space_info()["id"] not in (0, a["id"]),
            str(spaces.last_space_info()),
        )

        # 检索账本：去重缓存 / 写后失效 / 硬预算（run 级，聊天不受限）
        import asyncio as _aio

        from openharness.tools.base import ToolExecutionContext as _TEC
        from workbench import tools as _tools

        codewrite.write_file("gate.txt", "alpha beta\n", ws=b["id"], actor="selftest")
        ctx = _TEC(cwd=Path(spaces.space_root(b["id"])), metadata={})
        token = codewrite.bind_run(990001)
        try:
            grep = _tools.CodeGrepTool()
            r1 = _aio.run(grep.execute(_tools.CodeGrepInput(query="alpha", space=str(b["id"])), ctx))
            r2 = _aio.run(grep.execute(_tools.CodeGrepInput(query="alpha", space=str(b["id"])), ctx))
            check("同参检索去重命中", "去重命中" in r2.output and r1.output in r2.output)
            codewrite.write_file("gate.txt", "alpha gamma\n", ws=b["id"], actor="selftest")
            r3 = _aio.run(grep.execute(_tools.CodeGrepInput(query="alpha", space=str(b["id"])), ctx))
            check("写入后缓存失效", "去重命中" not in r3.output and "gamma" in r3.output)
            _tools._SEARCH_USED[(990001, _tools._SEARCH_STAGE)] = (
                _tools.SEARCH_STAGE_BUDGETS[_tools._SEARCH_STAGE]
            )
            r4 = _aio.run(grep.execute(_tools.CodeGrepInput(query="gamma", space=str(b["id"])), ctx))
            check("预算用尽返回收敛指引", "检索预算已用尽" in r4.output)
        finally:
            codewrite.unbind_run(token)
            _tools.reset_run_search(990001)
        r5 = _aio.run(grep.execute(_tools.CodeGrepInput(query="gamma", space=str(b["id"])), ctx))
        check("聊天(run 0)不受预算限制", "检索预算已用尽" not in r5.output)

        # ---- backups 保留期：临时 BACKUP_ROOT，过期才清、新备份不动 ----
        from datetime import datetime, timedelta

        old_root = codewrite.BACKUP_ROOT
        codewrite.BACKUP_ROOT = tmp / "backups"
        try:
            old_stamp = (datetime.now() - timedelta(days=20)).strftime("%Y%m%d-%H%M%S") + "-000"
            new_stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-000"
            for stamp in (old_stamp, new_stamp):
                d = codewrite.BACKUP_ROOT / stamp / "ws1"
                d.mkdir(parents=True)
                (d / "f.txt").write_text("x" * 100, encoding="utf-8")
            r = codewrite.prune_backups(days=14, dry_run=True)
            check("保留期 dry-run 只列不删", r["count"] == 1 and r["freed"] == 0
                  and (codewrite.BACKUP_ROOT / old_stamp).exists())
            r = codewrite.prune_backups(days=14, dry_run=False)
            check("保留期真删过期留新", r["count"] == 1 and r["freed"] >= 100
                  and not (codewrite.BACKUP_ROOT / old_stamp).exists()
                  and (codewrite.BACKUP_ROOT / new_stamp).exists())
        finally:
            codewrite.BACKUP_ROOT = old_root

        spaces.delete_space(b["id"])
        try:
            spaces.delete_space(base["id"])
            check("最后一个空间不可删", False)
        except spaces.SpaceError:
            check("最后一个空间不可删", True)
    finally:
        settings.db_path, settings.code_root = old_db, old_root
        settings.db_url = old_url
        settings.index_db_path = old_index
        db_module.dbio.reset()
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for item in checks if item["ok"])
    return {
        "ok": passed == len(checks),
        "total": len(checks),
        "passed": passed,
        "checks": checks,
    }


if __name__ == "__main__":
    result = run()
    for item in result["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        detail = f"　{item['detail']}" if item["detail"] else ""
        print(f"[{mark}] {item['name']}{detail}")
    print(f"\n{result['passed']}/{result['total']} 通过")
    raise SystemExit(0 if result["ok"] else 1)
