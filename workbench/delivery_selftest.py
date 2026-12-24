"""Offline delivery regressions. Run with python -m workbench.delivery_selftest."""
from __future__ import annotations

import asyncio
import atexit
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

if __name__ == "__main__":
    home = tempfile.TemporaryDirectory(prefix="wb-delivery-", dir=Path.cwd())
    atexit.register(home.cleanup)  # 显式清理：模块级 TemporaryDirectory 依赖退出 GC 不可靠
    os.environ.update(WORKBENCH_DATA_HOME=home.name, WORKBENCH_DATA_DIR=home.name + "/data",
                      WORKBENCH_TREE="0", WORKBENCH_LLM="0", WORKBENCH_REPAIR_ATTEMPTS="1",
                      WORKBENCH_DB_CONFIG=home.name + "/db.json", WORKBENCH_DB_URL="",
                      WORKBENCH_FINAL_VERIFY="1")
    from workbench import codewrite, db, gitflow, isolation, models, project, repo, runner, spaces
    from workbench.tools import runtime
    db.init_db()


class Delivery(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(dir=home.name))
        self.ws = spaces.create_space(self.base.name, self.base, activate=False)["id"]

    def test_checks(self):
        paths = [f"x{i}.py" for i in range(13)]
        for rel in paths:
            (self.base / rel).write_text("v = 1")
        (self.base / paths[-1]).write_text("v = ")
        results = project.verify(self.base, paths, self.ws, 0, runner._java_compile_plan, lambda: None, 5)
        self.assertEqual(len(results), len(paths))
        self.assertEqual(project.outcome([], [], results, []), "验证失败")
        self.assertEqual(project.outcome([], [], [], []), "未验证")
        self.assertEqual(project.outcome([], [{}], results[:-1], []), "部分完成")
        self.assertEqual(project.outcome([], [], [{"status": "blocked"}], []), "受阻")
        self.assertNotIn("workbench", results[0]["cmd"])

    def test_rules_and_checkpoint(self):
        child = self.base / "src"
        child.mkdir()
        (self.base / "AGENTS.md").write_text("root-rule")
        (child / "AGENTS.md").write_text("ignored-rule")
        (child / "AGENTS.override.md").write_text("child-rule")
        rules = project.guidance(self.base, ["src/x.py"])
        self.assertLess(rules.index("root-rule"), rules.index("child-rule"))
        self.assertNotIn("ignored-rule", rules)
        file = child / "x.py"
        file.write_text("x=1")
        items = [dict(writes=["src/x.py"], status="done")]
        project.checkpoint(self.base, items)
        self.assertEqual(project.restored(self.base, items)[0]["status"], "done")
        file.write_text("x=2")
        self.assertEqual(project.restored(self.base, items)[0]["status"], "pending")

    def test_parallel_git(self):
        git = gitflow.git
        git(self.base, "init", "-b", "main")
        git(self.base, "config", "user.name", "Test")
        git(self.base, "config", "user.email", "test@example.invalid")
        (self.base / "main.py").write_text("x = 0\n")
        git(self.base, "add", "main.py")
        git(self.base, "commit", "-m", "base")
        original = spaces.space_id()
        def branch(i):
            ws = gitflow.create(self.ws, i)
            with spaces.pinned(ws):
                with self.assertRaises(spaces.SpaceError):
                    spaces.space_root(self.ws)
                root = spaces.space_root()
                codewrite.write_file("main.py", f"x = {i}\n", run_id=i)
                hashes = project.fingerprint(root, ["main.py"])
                db.kv_set(f"verified:{i}", json.dumps(hashes))
                run = dict(id=i, ws_id=ws, status="done", mode="live", title=f"test {i}")
                page = gitflow.review(run)
                self.assertIn(f"+x = {i}", page["diff"])
                with self.assertRaises(ValueError):
                    gitflow.action(run, "commit", "stale")
                return run, gitflow.action(run, "commit", page["head"])
        def isolated(i):
            try:
                return branch(i)
            finally:
                db.dbio.close_thread_connections()
        with ThreadPoolExecutor(2) as pool:
            a, b = pool.map(isolated, [1001, 1002])
        self.assertEqual(spaces.space_id(), original)
        self.assertEqual((self.base / "main.py").read_text(), "x = 0\n")
        gitflow.action(a[0], "merge", a[1])
        with self.assertRaises(ValueError):
            gitflow.action(b[0], "merge", b[1])
        self.assertEqual(git(self.base, "status", "--short"), "")
        self.assertEqual((self.base / "main.py").read_text(), "x = 1001\n")

    def test_automatic_merge(self):
        git = gitflow.git
        git(self.base, "init", "-b", "main")
        git(self.base, "config", "user.name", "Test")
        git(self.base, "config", "user.email", "test@example.invalid")
        git(self.base, "commit", "--allow-empty", "-m", "base")
        for i in [2001, 2002]:
            ws = gitflow.create(self.ws, i)
            root = spaces.space_root(ws)
            (root / "work.py").write_text(f"x = {i}\n")
            db.kv_set(f"verified:{i}", json.dumps(project.fingerprint(root, ["work.py"])))
            if i == 2001:
                gitflow.integrate(i, ws, "merge")
            else:
                git(self.base, "commit", "--allow-empty", "-m", "different HEAD")
                with self.assertRaisesRegex(ValueError, "基线发生变化"):
                    gitflow.integrate(i, ws, "must not merge")
            self.assertEqual((self.base / "work.py").read_text(), "x = 2001\n")

    def test_api(self):
        import httpx
        from workbench.web import app
        async def call():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                task = repo.create_task("演练 main.py")
                url = f"/api/tasks/{task['id']}/run"
                denied = await client.post(url, json={"mode":"dry", "worktree":True, "space":str(self.ws)})
                self.assertEqual(denied.status_code, 400)
                response = await client.post(url, json={"mode":"dry", "space":str(self.ws)})
                run_id = response.json()["run"]["id"]
                run = runner.wait(run_id, 10)
                self.assertEqual(run["status"], "done", run.get("error"))
                url = f"/api/runs/{run_id}/git"
                d = (await client.get(url)).json()
                self.assertFalse(d["git"])
                self.assertIn("sandbox", d["project"])
                self.assertEqual((await client.post(url,json={"op":"commit"})).status_code, 403)
        with (patch("workbench.dispatch.submit_auto_review") as review,
              patch("workbench.feishu_docs.auto_sync_bg"), patch("workbench.dispatch.run_finished")):
            asyncio.run(call())
            review.assert_not_called()

    def test_untrusted_mcp(self):
        (self.base / ".mcp.json").write_text("{}")
        with patch.dict(os.environ, WORKBENCH_MCP_TRUSTED_SHA256=""):
            self.assertEqual(asyncio.run(runner._mcp_tools(self.base, unittest.mock.Mock())), ([], None))
        for name in ["mcp__x__call", "project_terminal"]:
            self.assertFalse(runtime.permission.evaluate(name, is_read_only=False).allowed)

    def _decision(self, run_id, tool, option):
        import time
        end = time.monotonic() + 6
        while time.monotonic() < end:
            a = runner.approval_payload(run_id)
            if a["pending"]:
                self.assertEqual(a["kind"], "permission")
                self.assertEqual(a["tool"], tool)
                with self.assertRaises(runner.RunError):
                    runner.decide_all_approvals(run_id, True)
                with self.assertRaises(runner.RunError):
                    runner.decide_approval(run_id, True, a["seq"])
                runner.decide_approval(run_id, True, a["seq"], option)
                return
            self.assertEqual(runner.get_run(run_id)["error"], "")
            time.sleep(.03)
        self.fail("missing permission " + tool)

    def test_permission_flow(self):
        git = gitflow.git
        git(self.base, "init", "-b", "main")
        git(self.base, "config", "user.name", "Test")
        git(self.base, "config", "user.email", "test@example.invalid")
        (self.base / "main.py").write_text("x = 0\n")
        git(self.base, "add", "main.py")
        git(self.base, "commit", "-m", "base")
        cfg = dict(ready=True, api_key="offline-model-not-used", model="offline", key="fake")
        async def execute(engine, prompt, w, *args, **kwargs):
            codewrite.write_file("main.py", "x = 42\n")
            return ["wrote main.py"], [], 1
        with (patch.object(models, "resolve", return_value=cfg),
              patch.object(models, "resolve_wave", return_value=cfg),
              patch.object(runner, "_consume", execute),
              patch.object(runner, "_decompose_plan", AsyncMock(return_value=[{"text":"修改 main.py","files":["main.py"]}])),
              patch.object(runner, "SEARCH_MAX_TURNS", 0), patch.object(runner, "SUMMARY_MAX_TURNS", 0),
              patch.object(runner, "_APPROVE_TIMEOUT", 8),
              patch("workbench.notify.emit"), patch("workbench.feishu_docs.auto_sync_bg"),
              patch("workbench.dispatch.run_finished"), patch("workbench.dispatch.submit_auto_review")):
            for option in ["stop", "branch", "local"]:
                task = repo.create_task("修改 main.py")
                run_id = runner.start(task["id"], "live", self.ws, interactive=True)["id"]
                self._decision(run_id, "git_workspace", option)
                if option == "branch":
                    self._decision(run_id, "git_merge", "keep")
                final = runner.wait(run_id, 8)
                self.assertEqual(final["status"], "cancelled" if option == "stop" else "done", final["error"])
                self.assertEqual((self.base / "main.py").read_text(), "x = 42\n" if option == "local" else "x = 0\n")
                if option == "branch":
                    self.assertNotEqual(final["ws_id"], self.ws)
                    self.assertEqual((spaces.space_root(final["ws_id"]) / "main.py").read_text(), "x = 42\n")

    def test_scoped_permission(self):
        from collections import deque
        from workbench import run_permissions
        from unittest.mock import Mock
        w = Mock(run_id=2255, root=self.base, computer_read=False)
        w.step.side_effect = range(1,100)
        token = codewrite.bind_run(w.run_id)
        state = run_permissions.interactive.set(True)
        try:
            for name in ("computer", "web_fetch", "web_search"):
                self.assertTrue(runtime.permission.evaluate(name, is_read_only=True).requires_confirmation)
            queue = {"computer":deque([{"op":"windows"},{"op":"find"},{"op":"type","app":"Safari","value":"demo"}]),
                     "web_search":deque([{"query":"demo"}])}
            gate = runner._approval_hook(w, queue, policy="smart")
            with patch.object(run_permissions, "ask", side_effect=["view", "deny", "once"]) as ask:
                self.assertTrue(asyncio.run(gate("computer","")))
                self.assertTrue(asyncio.run(gate("computer","")))
                self.assertFalse(asyncio.run(gate("computer","")))
                self.assertTrue(asyncio.run(gate("web_search","")))
                self.assertEqual(ask.call_count,3)
            with patch("workbench.notify.emit"), patch.object(runner,"_APPROVE_TIMEOUT",.01):
                self.assertFalse(asyncio.run(run_permissions.authorize_tool(w, "project_terminal", {"argv":["echo"]}, "echo")))
                self.assertFalse(runner.approval_payload(w.run_id)["pending"])
        finally:
            codewrite.unbind_run(token)
            run_permissions.interactive.reset(state)

    def test_permission_file_list(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from workbench import computer_tools, run_permissions

        w = Mock(run_id=2256, root=self.base)
        context = SimpleNamespace(cwd=str(self.base), metadata={"workbench": True, "run_id": w.run_id})
        args = {"op": "organize"}
        (self.base / "old.txt").write_text("approved")

        async def execute():
            with patch.object(run_permissions, "ask", return_value="once") as ask:
                self.assertTrue(await run_permissions.authorize_tool(w, "computer", args, ""))
                self.assertIn("old.txt", ask.call_args.args[3])
            (self.base / "new.txt").write_text("unapproved")
            tool = computer_tools.ComputerTool()
            with patch.object(computer_tools, "available", return_value=True):
                result = await tool.execute(args, context)
                self.assertFalse(result.is_error, result.output)
                self.assertTrue((await tool.execute(args, context)).is_error)
            self.assertTrue((self.base / "new.txt").exists())
            self.assertTrue((self.base / "TXT" / "old.txt").exists())

        self.addCleanup(computer_tools.reset_computer_budget, "run:2256")
        asyncio.run(execute())

    def test_live(self):
        cfg = dict(ready=True, api_key="not-a-real-key-for-an-offline-test", model="offline", key="fake")
        async def execute(engine, prompt, w, *args, **kwargs):
            codewrite.write_file("main.py", "x =\n")
            return ["wrote main.py"], [], 1
        async def repair(w, **kwargs):
            if should_fix:
                codewrite.write_file("main.py", "x = 42\n")
            return "attempted", [], False
        with (patch.object(models, "resolve", return_value=cfg),
              patch.object(models, "resolve_wave", return_value=cfg),
              patch.object(runner, "_consume", execute), patch.object(runner, "_run_child", repair),
              patch.object(runner, "_decompose_plan", AsyncMock(return_value=[{"text":"修改 main.py","files":["main.py"]}])),
              patch.object(runner, "SEARCH_MAX_TURNS", 0), patch.object(runner, "SUMMARY_MAX_TURNS", 0),
              patch("workbench.feishu_docs.auto_sync_bg"), patch("workbench.dispatch.run_finished"),
              patch("workbench.dispatch.auto_review_enabled", return_value=True),
              patch("workbench.dispatch.submit_auto_review") as submitted):
            for should_fix in [False, True]:
                task = repo.create_task("修改 main.py")
                job = runner.start(task["id"], "live", self.ws)
                result = runner.wait(job["id"], 10)
                self.assertEqual(result["status"], "done" if should_fix else "failed", result["error"])
                if not should_fix:
                    self.assertEqual(result["error"], "验证失败")
                    submitted.assert_not_called()
                else:
                    self.assertTrue(any("验证失败，修复" in step["title"] for step in result["steps"]))
                    self.assertEqual((self.base / "main.py").read_text(), "x = 42\n")
                    self.assertEqual(json.loads(db.kv_get(f"verified:{job['id']}")), project.fingerprint(self.base, ["main.py"]))
            import time
            deadline = time.monotonic() + 2
            while not submitted.called and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(submitted.call_count, 1)
            from workbench.delivery_bench import report
            with patch.object(isolation, "execute", return_value=subprocess.CompletedProcess([], 0, "", "")):
                case = {"run_id":job["id"], "checks":["python -m compileall ."], "expected_files":["main.py"]}
                self.assertEqual(report([case])["success_rate"], 1)
                (self.base / "main.py").write_text("x=11")
                self.assertIsNone(report([case])["success_rate"])

    @unittest.skipUnless(os.getenv("WB_TEST_OS") == "1", "OS sandbox test requires WB_TEST_OS=1")
    def test_sandbox(self):
        (self.base / ".env").write_text("fixture")
        (self.base / "app.py").write_text("value=42")
        script = """from pathlib import Path
import socket, os
assert not Path('.env').exists() and 'FAKE_TOKEN' not in os.environ
Path('output').write_text('test')
try:
    socket.socket().connect(('127.0.0.1', 1))
except PermissionError:
    pass
else:
    raise AssertionError('network')
"""
        with patch.dict(os.environ, FAKE_TOKEN="secret"):
            result = isolation.execute(self.base, self.base, ["python", "-c", script], 10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.base / "output").exists())
        with self.assertRaises(subprocess.TimeoutExpired):
            isolation.execute(self.base, self.base, ["python", "-c", "import time; time.sleep(10)"], 1)
        (self.base / "test").mkdir()
        (self.base / "test/test_app.py").write_text(
            "import unittest\nfrom app import value\nclass TestValue(unittest.TestCase):\n"
            "    def test_value(self): self.assertEqual(value,42)\n")
        results = project.verify(self.base, ["app.py"], self.ws, 0, runner._java_compile_plan, lambda: None, 20)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(x["ok"] for x in results), results)
        (self.base / "app.py").write_text("value=41")
        results = project.verify(self.base, ["app.py"], self.ws, 0, runner._java_compile_plan, lambda: None, 20)
        self.assertEqual(project.outcome([], [], results, []), "验证失败", results)


if __name__ == "__main__":
    unittest.main(verbosity=2)
