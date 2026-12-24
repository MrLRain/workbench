"""链路自测：任务 → 运行 → 修改项 / 产出文档 / 依据。

固定用临时 SQLite + 临时目录，不碰线上 MySQL，也不产生 API 费用。
运行：``python -m workbench.trace_selftest`` 或 ``wb.cmd trace selftest``
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from workbench import codewrite, repo, spaces, trace
from workbench import db as db_module
from workbench.config import settings


def _new_run(task_id: int, ws_id: int, title: str) -> int:
    """直接建一条运行记录，模拟「正在执行」，不依赖模型。"""
    with db_module.transaction() as tx:
        cur = tx.execute(
            "INSERT INTO task_runs(task_id,ws_id,title,status,phase,mode,progress,"
            "created_at,started_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (task_id, ws_id, title, "running", "act", "live", 50,
             "2026-11-16T10:00:00+08:00", "2026-11-16T10:00:00+08:00"),
        )
        return int(cur.lastrowid or 0)


def run() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def ck(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:220]})

    old = (
        settings.db_path, settings.doc_root, settings.doc_root_pinned,
        settings.db_url, settings.use_llm, settings.index_db_path,
    )
    # macOS 临时目录在 /private/var 下会被 validate_root 判成系统目录，放到项目目录里。
    tmp = Path(tempfile.mkdtemp(prefix="wb-trace-", dir=Path.cwd()))
    try:
        settings.db_path = tmp / "test.db"
        settings.doc_root = tmp
        settings.doc_root_pinned = True
        settings.db_url = ""          # 临时 SQLite，不碰线上库
        settings.use_llm = False
        settings.index_db_path = tmp / "index.db"  # 索引库也隔离，避免串生产空间号
        db_module.dbio.reset()
        db_module.init_db()

        space = spaces.create_space("trace-test", tmp, kind="repo", activate=True)
        ws = int(space["id"])
        task = repo.create_task(
            title="修复登录超时 login timeout", est_days=1, description="弱网超时"
        )
        tid = int(task["id"])

        # --- 一次运行：写代码 + 产文档 + 改代码 ---
        run_id = _new_run(tid, ws, task["title"])
        ck("运行记录已建", run_id > 0, f"run {run_id}")
        token = codewrite.bind_run(run_id)
        try:
            w_code = codewrite.write_file(
                "app/login.py", "def login():\n    return 'ok'\n", ws=ws
            )
            w_doc = codewrite.write_file(
                "docs/login-timeout.md", "# 登录超时\n\n把超时做成可配置。\n", ws=ws
            )
            w_patch = codewrite.patch_file(
                "app/login.py", "return 'ok'", "return 'timeout'", ws=ws
            )
        finally:
            codewrite.unbind_run(token)

        rows = db_module.connection().execute(
            "SELECT * FROM code_writes WHERE id IN (?,?,?) ORDER BY id",
            (w_code["id"], w_doc["id"], w_patch["id"]),
        ).fetchall()
        ck("写入带上 run_id", all(int(r["run_id"]) == run_id for r in rows),
           "、".join(str(r["run_id"]) for r in rows))
        ck("写入带上 task_id", all(int(r["task_id"]) == tid for r in rows),
           "、".join(str(r["task_id"]) for r in rows))

        d = trace.task_trace(tid)
        ck("链路找到 3 个修改项", d["stats"]["changes"] == 3, str(d["stats"]))
        ck("统计覆盖 2 个文件", d["stats"]["files"] == 2, str(d["stats"]["files"]))
        ck("识出 1 篇产出文档", d["stats"]["docs"] == 1,
           "、".join(x["path"] for x in d["docs"]))
        ck("产出文档标成新建", d["docs"] and d["docs"][0]["created"] is True,
           str(d["docs"][:1]))
        ck("代码不被算作文档",
           all(not c["is_doc"] for c in d["changes"] if c["path"].endswith(".py")))
        ck("运行汇总带改动数",
           d["runs"] and int(d["runs"][0]["change_count"]) == 3,
           str(d["runs"][0]["change_count"]) if d["runs"] else "no run")

        # --- diff：新建 / 修改两种形态 ---
        new_diff = trace.diff(int(w_code["id"]))
        ck("新建文件 diff 为 new", new_diff["kind"] == "new", new_diff["kind"])
        ck("新建 diff 有增行", new_diff["added"] >= 2, str(new_diff["added"]))
        mod_diff = trace.diff(int(w_patch["id"]))
        ck("修改文件 diff 为 modified", mod_diff["kind"] == "modified", mod_diff["kind"])
        ck("修改 diff 同时有增删", mod_diff["added"] == 1 and mod_diff["removed"] == 1,
           f"+{mod_diff['added']} -{mod_diff['removed']}")
        ck("diff 里能看到新内容", "timeout" in mod_diff["diff"], mod_diff["diff"][:80])
        ck("删除记录不产生假 diff",
           trace.diff(int(w_doc["id"]))["path"].endswith(".md"))
        # 后续改成 timeout 之后，第一次写入的 diff 仍应是当时的 ok
        snap = trace.diff(int(w_code["id"]))
        ck("历史 diff 用写入时快照", "ok" in snap["after"] and "timeout" not in snap["after"],
           snap["after"][:60])
        ck("diff 标明来源是快照", snap.get("after_source") == "snapshot",
           str(snap.get("after_source")))

        # --- 依据与验证（模拟采集点写入） ---
        from workbench import runner as runner_mod

        runner_mod._record_refs(
            run_id, {"id": tid}, ws,
            [{"path": "app/login.py", "score": 8, "kind": "code",
              "hits": [{"line": 2, "text": "return 'ok'"}]}],
            [{"doc": "docs/login-timeout.md", "heading": "登录超时", "score": 3.2, "start_line": 1}],
        )
        runner_mod._add_artifacts(run_id, tid, ws, "verify", [
            {"op": "check", "title": "语法检查", "detail": "通过"}
        ])
        d2 = trace.task_trace(tid)
        ck("依据代码已登记", len(d2["refs"]["code"]) == 1,
           str(len(d2["refs"]["code"])))
        ck("依据文档已登记", len(d2["refs"]["doc"]) == 1,
           str(len(d2["refs"]["doc"])))
        ck("验证结果已登记", len(d2["verify"]) == 1 and d2["verify"][0]["title"] == "语法检查")

        # --- 跨任务不串 ---
        task2 = repo.create_task(title="另一个任务 another task", est_days=0.5)
        tid2 = int(task2["id"])
        run2 = _new_run(tid2, ws, task2["title"])
        token = codewrite.bind_run(run2)
        try:
            w_other = codewrite.write_file("app/other.py", "x = 1\n", ws=ws)
        finally:
            codewrite.unbind_run(token)
        d_other = trace.task_trace(tid2)
        paths2 = {c["path"] for c in d_other["changes"]}
        ck("任务 2 只看到自己的改动", paths2 == {"app/other.py"}, "、".join(sorted(paths2)))
        paths1 = {c["path"] for c in trace.task_trace(tid)["changes"]}
        ck("任务 1 不混入任务 2", "app/other.py" not in paths1, "、".join(sorted(paths1)))

        # --- 反查：修改项 → 任务 ---
        rev = trace.list_changes(task_id=tid)
        ck("按任务列修改项", rev["count"] == 3, str(rev["count"]))
        ck("修改项带任务标题", "登录超时" in rev["changes"][0]["task_title"],
           rev["changes"][0]["task_title"])
        rev_q = trace.list_changes(query="login.py")
        ck("按路径过滤", rev_q["count"] == 2, str(rev_q["count"]))
        rev_run = trace.list_changes(run_id=run2)
        ck("按运行过滤", rev_run["count"] == 1, str(rev_run["count"]))
        ck("老写入不进修改项",
           all(c["id"] != int(w_other["id"]) or c["run_id"] == run2 for c in rev["changes"]))

        # --- 工具层：run_id 由 ToolExecutionContext.metadata 传进来 ---
        import asyncio as _asyncio

        from openharness.tools.base import ToolExecutionContext

        from workbench.tools import CodeWriteInput, CodeWriteTool

        ctx = ToolExecutionContext(cwd=tmp, metadata={"run_id": run2})
        res = _asyncio.run(
            CodeWriteTool().execute(
                CodeWriteInput(path="app/tool_written.py", content="Y = 2\n", space=str(ws)),
                ctx,
            )
        )
        tool_row = db_module.connection().execute(
            "SELECT run_id, task_id FROM code_writes WHERE path='app/tool_written.py'"
        ).fetchone()
        ck("工具层写入带上上下文 run_id",
           tool_row is not None and int(tool_row["run_id"]) == run2,
           f"{dict(tool_row) if tool_row else 'no row'} / {getattr(res, 'ok', '?')}")
        ck("工具层写入归到对应任务",
           tool_row is not None and int(tool_row["task_id"]) == tid2,
           str(tool_row["task_id"]) if tool_row else "—")

        # --- 老数据兜底：actor='run:N' 但 run_id 没回填 ---
        third = _new_run(tid, ws, "历史运行")
        with db_module.transaction() as tx:
            tx.execute(
                "INSERT INTO code_writes(ts,ws_id,actor,op,path,backup,bytes,detail,run_id,task_id)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("2026-11-15T09:00:00+08:00", ws, f"run:{third}", "write",
                 "app/legacy.py", "", 10, "历史", 0, 0),
            )
        d3 = trace.task_trace(tid)
        legacy = [c for c in d3["changes"] if c["path"] == "app/legacy.py"]
        ck("老写入按 actor 兜底命中", len(legacy) == 1, f"{len(legacy)} 条")

        # --- 有链路的任务列表 ---
        traced = trace.list_traced_tasks(10)
        ids = {int(x["id"]) for x in traced}
        ck("有链路的任务能列出来", tid in ids and tid2 in ids, "、".join(map(str, sorted(ids))))
        ck("任务带运行次数",
           all(int(x["run_count"]) >= 1 for x in traced if int(x["id"]) in (tid, tid2)))

        # --- 回滚后修改项仍在（账本不丢） ---
        before = trace.task_trace(tid)["stats"]["changes"]
        codewrite.revert(int(w_code["id"]), actor="test")
        after = trace.task_trace(tid)["stats"]["changes"]
        ck("回滚不抹掉链路记录", after >= before, f"{before} → {after}")
        ck("回滚后文件已删", not (tmp / "app" / "login.py").exists())

    finally:
        settings.db_path, settings.doc_root, settings.doc_root_pinned, \
            settings.db_url, settings.use_llm, settings.index_db_path = old
        db_module.dbio.reset()
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for c in checks if c["ok"])
    return {
        "ok": passed == len(checks),
        "passed": passed,
        "total": len(checks),
        "checks": checks,
    }


def main() -> None:
    result = run()
    for item in result["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        detail = f"　{item['detail']}" if item["detail"] else ""
        print(f"[{mark}] {item['name']}{detail}")
    print(f"\n{result['passed']}/{result['total']} 通过")
    if not result["ok"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
