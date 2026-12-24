"""python -m workbench.computer_selftest。模拟窗口与模型，文件操作只在临时目录内执行。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

if __name__ == "__main__":
    _home = tempfile.TemporaryDirectory()
    os.environ["WORKBENCH_DATA_HOME"] = _home.name

from workbench import computer as pc, mac_control as mac
from workbench import computer_tools as ct


class ComputerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.origin = "http://127.0.0.1:8787"
        self.win = Mock()
        self.win.get_current_url.return_value = self.origin + "/"
        self.win.create_confirmation_dialog.return_value = True
        self.win.create_file_dialog.return_value = (str(self.root),)
        self.audit = self.enterContext(patch.object(pc, "_audit"))
        self.enterContext(patch.object(pc.settings, "permission_mode", "default"))
        self.perform = self.enterContext(patch.object(mac, "perform", return_value="完成"))

    def submit(self, text, model=False):
        return pc.run(self.win, self.origin, text, model)

    def test_browser(self):
        steps = pc.parse("用 Chrome 打开 https://example.org；查看控件；填写 姓名=小明；点击 搜索")
        self.assertEqual([a.op for a in steps], ["browse", "inspect", "fill", "click"])
        self.assertEqual(steps[2].target, "姓名")
        self.assertEqual(steps[3].app, "Chrome")
        self.assertEqual(pc.parse("搜索 北京天气")[0].app, "Safari")

    def test_deny(self):
        for cmd in ("打开终端", "用 Safari 打开 file:///tmp/test", "打开 https://user:pwd@example.org",
                    "在 Safari 按 cmd+q", "在 Safari 输入 a\x00b", "打开计算器；" * 8 + "查看窗口"):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                pc.parse(cmd)
        with patch.object(pc.settings, "permission_mode", "readonly"):
            for cmd in ("整理文件", "打开 Chrome", "在 Safari 输入 hello"):
                with self.assertRaises(ValueError):
                    pc.parse(cmd)

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_cancel_and_origin(self):
        self.win.create_confirmation_dialog.return_value = False
        self.assertIn("取消", self.submit("打开计算器"))
        self.win.get_current_url.return_value = "https://example.org/"
        self.assertIn("主窗口", self.submit("打开计算器"))
        self.perform.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_actions(self):
        self.submit("打开文本编辑；按 cmd+n；输入 会议记录")
        self.assertIn("会议记录", self.win.create_confirmation_dialog.call_args.args[1])
        self.assertEqual([x.args[0].op for x in self.perform.call_args_list], ["open", "key", "type"])
        self.assertEqual(self.audit.call_count, 3)

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_stop(self):
        self.perform.side_effect = ValueError("应用已切换")
        self.assertIn("已切换", self.submit("打开文本编辑；按 cmd+n；输入 文字"))
        self.assertEqual(self.perform.call_count, 1)

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_auto_local_first(self):
        from workbench.desktop import _DesktopApi

        api = _DesktopApi(self.origin)
        api._bind(self.win)
        with patch("workbench.models.resolve") as resolve:
            api.computer_run("用 Chrome 搜索 上海天气")
            self.assertEqual(self.perform.call_args.args[0].op, "search")
            self.assertEqual(self.win.create_confirmation_dialog.call_count, 1)
            self.assertIn("上海天气", self.win.create_confirmation_dialog.call_args.args[1])
            for text in ("在 Safari 按 cmd+q", "打开终端", "打开 https://user:pwd@example.org", "查看窗口；" * 8 + "查看窗口"):
                api.computer_run(text)
            with patch.object(pc.settings, "permission_mode", "readonly"):
                api.computer_run("打开计算器")
                api.computer_run("能否帮我算一下")
            api.computer_run("能否帮我算一下", False)
            resolve.assert_not_called()
            self.assertEqual(self.perform.call_count, 1)
            self.assertEqual(self.win.create_confirmation_dialog.call_count, 1)

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_desktop_activity(self):
        from workbench.desktop import _DesktopApi

        api = _DesktopApi(self.origin)
        api._bind(self.win)
        self.win.create_confirmation_dialog.return_value = False
        self.assertEqual(api.computer_run_report("打开 Chrome")["steps"], [])
        self.perform.assert_not_called()
        self.win.create_confirmation_dialog.return_value = True
        report = api.computer_run_report("用 Chrome 搜索 上海天气；填写 姓名=小明")
        self.assertEqual(len(report["steps"]), 2)
        self.assertTrue(all(s["browser"] for s in report["steps"]))
        self.assertIn("上海天气", report["steps"][0]["title"])
        self.assertNotIn("小明", str(report))
        self.assertFalse(api.computer_run_report("打开计算器")["steps"][0]["browser"])

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_auto_consent(self):
        cfg = {"ready": True, "model": "demo-model"}
        command = "能否帮我算一下"
        with (patch("workbench.models.resolve", return_value=cfg),
              patch("workbench.models.llm_allowed", return_value=True),
              patch.object(pc, "model_plan", return_value=pc.parse("打开计算器")) as plan):
            self.win.create_confirmation_dialog.side_effect = [False, True, False, True, True]
            self.assertIn("未发送", self.submit(command, None))
            self.assertIn(command, self.win.create_confirmation_dialog.call_args.args[1])
            self.assertIn("demo-model", self.win.create_confirmation_dialog.call_args.args[1])
            plan.assert_not_called()
            self.assertIn("未执行", self.submit(command, None))
            plan.assert_called_once_with(command, cfg)
            self.assertIn("打开 计算器", self.win.create_confirmation_dialog.call_args.args[1])
            self.perform.assert_not_called()
            self.submit(command, None)
            self.assertEqual(self.perform.call_count, 1)

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_auto_unavailable_or_changed_origin(self):
        with (patch("workbench.models.resolve", return_value={"ready": False}) as resolve,
              patch("workbench.models.llm_allowed", return_value=True),
              patch.object(pc, "model_plan") as plan):
            self.assertIn("操作示例", self.submit("帮我算一下", None))
            self.win.create_confirmation_dialog.assert_not_called()
            resolve.return_value = {"ready": True, "model": "demo-model"}
            self.win.get_current_url.side_effect = [self.origin + "/", self.origin + "/", "https://example.org/"]
            self.assertIn("未发送", self.submit("帮我算一下", None))
            plan.assert_not_called()
            self.perform.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_model_preview(self):
        with patch("workbench.models.resolve", return_value={"ready": True, "api_key": "test", "model": "fake"}), \
                patch("workbench.models.llm_allowed", return_value=True), patch("openai.OpenAI") as client:
            msg = SimpleNamespace(content='[{"op":"open","app":"计算器"}]')
            create = client.return_value.__enter__.return_value.chat.completions.create
            create.return_value.choices = [SimpleNamespace(message=msg)]
            self.win.create_confirmation_dialog.side_effect = [False, True, False, True]
            self.submit("帮我算一下", True)
            create.assert_not_called()
            self.submit("帮我算一下", True)
            self.assertIn("计算器", self.win.create_confirmation_dialog.call_args.args[1])
            msg.content = '[{"op":"shell","value":"echo"}]'
            self.submit("未知操作", True)
            self.perform.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "Mac")
    def test_files(self):
        (self.root / "甲.pdf").write_text("A")
        (self.root / "乙.png").write_text("B")
        (self.root / ".env").write_text("keep")
        self.submit("按类型整理文件")
        self.assertEqual((self.root / "PDF/甲.pdf").read_text(), "A")
        self.assertTrue((self.root / "PNG/乙.png").is_file())
        self.assertTrue((self.root / ".env").is_file())
        self.assertIn("PDF/甲.pdf", self.submit("查找文件 pdf"))
        self.submit("新建文件夹 报表；移动 PDF/甲.pdf 到 报表/月报.pdf")
        self.assertEqual((self.root / "报表/月报.pdf").read_text(), "A")
        (self.root / "甲.pdf").write_text("keep")
        self.assertIn("已存在", self.submit("移动 甲.pdf 到 报表/月报.pdf"))
        self.assertEqual((self.root / "甲.pdf").read_text(), "keep")
        self.assertEqual((self.root / "报表/月报.pdf").read_text(), "A")

    def test_boundaries(self):
        (self.root / "link").symlink_to(self.root.parent)
        for path in ["../bad", "/tmp/bad", "link/bad", "sub/.hidden", "Demo.app/test"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                pc.prepare_files(pc.parse("新建文件夹 " + path), self.root)

    def test_focus(self):
        with patch.object(mac, "_front_pid", return_value=22), self.assertRaises(ValueError):
            mac._focus(23)


class ComputerToolTests(unittest.TestCase):
    """运行主体用的 computer 工具（computer_tools.py）：校验 / 只读分类 / 写预算 / 注册表注入。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.audit = self.enterContext(patch.object(pc, "_audit"))
        self.enterContext(patch.object(pc.settings, "permission_mode", "default"))
        self.perform = self.enterContext(patch.object(mac, "perform", return_value="窗口列表已返回"))
        ct.reset_computer_budget("run:777")
        self.addCleanup(ct.reset_computer_budget, "run:777")

    def run_tool(self, payload):
        import asyncio

        from workbench.computer_tools import ComputerTool

        ctx = SimpleNamespace(cwd=str(self.root), metadata={"run_id": 777})
        return asyncio.run(ComputerTool().execute(payload, ctx))

    def test_readonly_classification(self):
        self.assertTrue(ct.computer_tools()[0].is_read_only({"op": "windows"}))
        self.assertTrue(ct.computer_tools()[0].is_read_only({"op": "find"}))
        self.assertFalse(ct.computer_tools()[0].is_read_only({"op": "move"}))
        self.assertFalse(ct.computer_tools()[0].is_read_only({"op": "type"}))

    def test_read_windows(self):
        result = self.run_tool({"op": "windows"})
        self.assertFalse(result.is_error)
        self.perform.assert_called_once()
        self.audit.assert_called_once()
        self.assertEqual(self.audit.call_args.args[0].op, "windows")
        self.assertEqual(self.audit.call_args.kwargs.get("actor"), "computer")

    def test_validation_rejects(self):
        for payload in [{"op": "open"}, {"op": "open", "app": "终端"},
                        {"op": "browse", "app": "Safari", "value": "file:///tmp/x"}]:
            with self.subTest(payload=payload):
                result = self.run_tool(payload)
                self.assertTrue(result.is_error, result.output)

    def test_write_budget(self):
        for index in range(8):
            result = self.run_tool({"op": "open", "app": "计算器"})
            self.assertFalse(result.is_error, f"第 {index + 1} 次不应失败")
        result = self.run_tool({"op": "open", "app": "计算器"})
        self.assertTrue(result.is_error)
        self.assertIn("上限", result.output)

    def test_file_move_with_guard(self):
        (self.root / "甲.pdf").write_text("A")
        result = self.run_tool({"op": "move", "value": "甲.pdf", "target": "报表/月报.pdf"})
        self.assertFalse(result.is_error, result.output)
        self.assertTrue((self.root / "报表/月报.pdf").is_file())
        # 目标已存在 → _fail 而不是覆盖
        (self.root / "乙.pdf").write_text("B")
        result = self.run_tool({"op": "move", "value": "乙.pdf", "target": "报表/月报.pdf"})
        self.assertTrue(result.is_error)
        self.assertIn("已存在", result.output)

    def test_registry_injection(self):
        from workbench.tools import CachingToolRegistry, runtime

        registry = CachingToolRegistry()
        for tool in runtime.registry.list_tools():
            registry.register(tool)
        from workbench.computer_tools import computer_tools

        for tool in computer_tools():
            registry.register(tool)
        self.assertIsNotNone(registry.get("computer"))
        self.assertIsNone(runtime.registry.get("computer"))  # 全局注册表保持干净


if __name__ == "__main__":
    unittest.main()
