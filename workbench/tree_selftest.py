"""工作树 + 习惯自测：临时 SQLite + 临时目录，全程离线、不花钱、不碰真实数据。

    python -m workbench.tree_selftest
    wb.cmd tree selftest

覆盖：一次只读演练结束后 tree.md 自动落盘、内容结构（请求 / 规划 / 清单状态）、
索引与列表、越界读取被拒、补历史幂等、聊天树追加与口令脱敏、习惯提炼的样本门槛、
手写区进提示词而模板示例不进、注入开关、整体关闭开关。
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from workbench import db as db_module
from workbench import engine, habits, repo, runner, spaces, tree
from workbench.config import settings

_AUTH_PY = '''"""登录相关。"""

DB = dict(host="127.0.0.1", user="demo", password="SuperSecret123")


def login(user: str, pwd: str) -> bool:
    timeout = 30
    return bool(user) and bool(pwd) and timeout > 0
'''

_TIMEOUT_PY = '''"""登录超时处理。"""


def handle_timeout(seconds: int = 30) -> str:
    return f"登录超时：超过 {seconds} 秒未响应"
'''


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _seed_history() -> None:
    """直接往库里塞一段像样的历史：8 次实际执行 + 4 次演练 + 审批记录 + 落盘记录。

    用来验证「样本够了才进提示词」——真实跑十几次 live 才能攒够样本，自测不能这么干。
    """
    live_ids: list[int] = []
    checklist = [
        {"text": "在 app/a.py 改 x", "status": "done", "turns": 3, "kind": "code", "writes": ["app/a.py"]},
        {"text": "产出 docs/说明.md", "status": "done", "turns": 2, "kind": "doc", "writes": ["docs/说明.md"]},
        {"text": "只读核对口径", "status": "done", "turns": 1, "kind": "check", "writes": []},
        {"text": "在 app/b.py 改 y", "status": "partial", "turns": 9, "kind": "code", "writes": []},
    ]
    import json

    blob = json.dumps(checklist, ensure_ascii=False)
    stamp = _now_iso()
    ins = (
        "INSERT INTO task_runs(task_id,ws_id,title,status,phase,mode,progress,plan,checklist,"
        "created_at,started_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    with db_module.transaction() as tx:
        # 先插入 3 次演练（编号更小）：其中 3 次实际执行之前，同一任务先演练过
        for i in range(3):
            tx.execute(ins, (100 + i, 0, f"先演练 {i}", "done", "report", "dry", 100, "[]", "[]",
                             stamp, stamp, stamp))
        for i in range(12):
            mode = "live" if i < 8 else "dry"
            cur = tx.execute(ins, (100 + i if i < 3 else 0, 0, f"历史任务 {i}", "done", "report", mode,
                                   100, "[]", blob, stamp, stamp, stamp))
            if mode == "live":
                live_ids.append(int(cur.lastrowid or 0))
        for rid in live_ids[:5]:
            tx.execute(
                "INSERT INTO run_steps(run_id,seq,kind,phase,title,tool,ok,item,ts) VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, 900, "approve", "act", "审批：已批准", "code_patch", 1, 1, stamp),
            )
        tx.execute(
            "INSERT INTO run_steps(run_id,seq,kind,phase,title,tool,ok,item,ts) VALUES(?,?,?,?,?,?,?,?,?)",
            (live_ids[0], 901, "approve", "act", "审批：已批准", "code_run", 1, 1, stamp),
        )
        for rid in live_ids[1:3]:
            tx.execute(
                "INSERT INTO run_steps(run_id,seq,kind,phase,title,tool,ok,item,ts) VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, 902, "approve", "act", "审批：已拒绝", "code_run", 0, 1, stamp),
            )
        notes = [
            "别管 LIMS_GZ，只改 lims 和 lims-web；改完先验证",
            "只改 workbench/runner.py，不要动测试；改完验证",
            "不要管 docs，只看 app；验证通过再汇报",
            "先给方案再动手，不要直接改",
            "先给个方案，确认后再改",
        ]
        for i, (rid, note) in enumerate(zip(live_ids[:5], notes)):
            tx.execute(
                "INSERT INTO run_steps(run_id,seq,kind,phase,title,detail,item,ts) VALUES(?,?,?,?,?,?,?,?)",
                (rid, 903 + i, "note", "intake", "附加指令", note, 0, stamp),
            )
        for i, rid in enumerate(live_ids[:6]):
            tx.execute(
                "INSERT INTO code_writes(ts,ws_id,actor,op,path,run_id) VALUES(?,?,?,?,?,?)",
                (stamp, 0, f"run:{rid}", "patch", f"app/a{i}.py", rid),
            )


def run() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    old = {
        "db_path": settings.db_path, "db_url": settings.db_url, "doc_root": settings.doc_root,
        "doc_root_pinned": settings.doc_root_pinned, "use_llm": settings.use_llm,
        "tree_dir": settings.tree_dir, "tree_enabled": settings.tree_enabled,
        "habits_inject": settings.habits_inject, "index_db_path": settings.index_db_path,
    }
    # macOS 临时目录在 /private/var 下会被 validate_root 判成系统目录，放到项目目录里。
    tmp = Path(tempfile.mkdtemp(prefix="wb-tree-", dir=Path.cwd()))
    tree_dir = Path(tempfile.mkdtemp(prefix="wb-tree-data-"))
    space_id = 0
    try:
        settings.db_path = tmp / "test.db"
        settings.doc_root = tmp
        settings.doc_root_pinned = True
        settings.db_url = ""               # 固定临时 SQLite，不碰线上库
        settings.use_llm = False           # 只跑只读演练，不产生 API 费用
        settings.tree_dir = tree_dir       # 工作树 / 习惯写到临时目录
        settings.tree_enabled = True
        settings.habits_inject = True
        settings.index_db_path = tmp / "index.db"  # 索引库也隔离，避免串生产空间号
        db_module.dbio.reset()
        db_module.init_db()
        habits._INJECT_CACHE.update(value=None, at=0.0)

        for rel, text in {"app/auth.py": _AUTH_PY, "app/login_timeout.py": _TIMEOUT_PY}.items():
            path = tmp / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        space_id = int(spaces.create_space("tree-test", tmp, kind="repo", activate=True)["id"])

        # --- 一次只读演练：结束后工作树应自动落盘 ---
        task = repo.create_task(title="修复 登录超时 login timeout", description="弱网下登录超时，需要可配置")
        run_id = int(runner.start(task["id"], "dry")["id"])
        final = runner.wait(run_id, timeout=120)
        check("演练跑完", final["status"] == "done", f"{final['status']} {final.get('error', '')}")

        deadline = time.time() + 10
        files: list[Path] = []
        while time.time() < deadline:
            files = sorted((tree_dir / "runs").glob("*/run-*/tree.md"))
            if files:
                break
            time.sleep(0.1)
        check("运行结束后自动落盘 tree.md", bool(files),
              str(files[0].relative_to(tree_dir)) if files else str(tree_dir))
        text = files[0].read_text(encoding="utf-8") if files else ""
        for needle, name in (
            (f"# 运行 #{run_id} · 修复 登录超时 login timeout", "标题带运行编号与任务名"),
            ("## 请求", "有「请求」一节"),
            ("## 规划（", "有「规划」一节"),
            ("## 清单（", "有「清单」一节"),
            ("- 模式：只读演练　状态：已完成　进度：100%", "文件头是列表能解析的固定格式"),
            ("## 改动与产出", "有「改动与产出」一节"),
        ):
            check(name, needle in text, needle)
        plan = [" ".join(str(s).split()) for s in (final.get("plan") or [])]
        check("只读演练把计划列成未勾选的清单", bool(plan) and all(
            f"[ ] {i + 1}. {s}　未执行" in text for i, s in enumerate(plan)), f"{len(plan)} 条")

        # --- 运行收尾后习惯会在旁边的线程里提炼一次 ---
        deadline = time.time() + 15
        while time.time() < deadline and not (tree_dir / "habits.json").is_file():
            time.sleep(0.1)
        check("运行结束后自动提炼一次习惯", (tree_dir / "habits.json").is_file())

        # --- 列表 / 索引 / 读取 ---
        entries = tree.list_entries(10)
        hit = entries[0] if entries else {}
        check("列表能认出运行与状态",
              hit.get("kind") == "run" and hit.get("run_id") == run_id and hit.get("status") == "done",
              str({k: hit.get(k) for k in ("kind", "run_id", "status", "title")}))
        index = tree_dir / "INDEX.md"
        check("索引已重建并链到这棵树",
              index.is_file() and hit.get("path", "@@") in index.read_text(encoding="utf-8"))
        read = tree.read_entry(hit.get("path", ""))
        check("按相对路径读回原文", read.get("content") == text)
        check("列表里的路径在 tree 目录内", read["path"] == hit["path"], read["path"])
        for bad in ("../outside.md", "runs/../../x.md", "INDEX.txt"):
            try:
                tree.read_entry(bad)
                check(f"越界 / 非 md 被拒：{bad}", False, "没有抛错")
            except tree.TreeError:
                check(f"越界 / 非 md 被拒：{bad}", True)
        again = tree.ensure_run_tree(run_id)
        check("已结束的运行直接给已落盘的原文", again.get("content") == text, again.get("path", ""))

        # --- 补历史：删了能补回来，不重复写 ---
        files[0].unlink()
        back = tree.backfill()
        check("补历史把缺的树补回来", back["written"] == 1 and files[0].is_file(), str(back))
        check("补历史幂等", tree.backfill()["written"] == 0)

        # --- 聊天树 ---
        tree.append_chat("加个任务：修复登录超时 password=SuperSecret123", "已创建任务 #2",
                         [{"tool": "task_create", "ok": True}], "rules")
        chat_file = tree_dir / "chat" / f"{datetime.now():%Y-%m-%d}" / "tree.md"
        chat = chat_file.read_text(encoding="utf-8") if chat_file.is_file() else ""
        check("聊天指令追加到当天的树", "- 问：加个任务" in chat and "- 动作：task_create" in chat)
        check("聊天树里的口令被抹掉", "SuperSecret123" not in chat and "password=***" in chat)
        asyncio.run(engine.handle("列出待办", "tree-selftest"))
        chat2 = chat_file.read_text(encoding="utf-8")
        check("聊天框的真实链路也会落树", chat2.count("## ") == chat.count("## ") + 1,
              f"{chat.count('## ')} → {chat2.count('## ')}")
        handled = asyncio.run(engine.handle("列出待办", "tree-selftest"))
        check("engine.handle 带回消息编号", int(handled.message_id) > 0, str(handled.message_id))
        view = tree.overview()
        check("overview 给全记忆页要的字段",
              {"enabled", "dir", "counts", "entries", "habits"} <= set(view)
              and view["counts"]["runs"] == 1 and view["counts"]["chat"] == 1, str(view["counts"]))

        # --- 习惯：样本不足时不乱下结论 ---
        _seed_history()
        out = habits.distill()
        lines = habits.prompt_lines()
        joined = "\n".join(lines)
        check("样本够了才出统计行", out["sample"]["finished"] >= 10 and "执行方式：" in joined,
              f"{out['sample']['finished']} 次 / {len(lines)} 行")
        check("任务类型按清单统计", "任务类型：改代码" in joined, joined[:120])
        check("先演练后执行能统计出来", "先演练再执行的 3/3" in joined)
        check("审批习惯：批准率与被拒最多的工具", "批准率 75%" in joined and "code_run 被拒最多（2 次）" in joined,
              next((ln for ln in lines if ln.startswith("审批")), "无审批行"))
        check("附加指令里的纠偏用语被识别", "限定范围" in joined and "要求先演练" in joined,
              next((ln for ln in lines if ln.startswith("附加指令")), "无附加指令行"))
        check("常改目录来自落盘记录", "常改目录：app（" in joined)
        for name in ("habits.md", "habits.json", "habits.manual.md"):
            check(f"提炼写出 {name}", (tree_dir / name).is_file())
        check("模板里的示例不会被当成习惯",
              not any("先只读演练给我看落点" in ln for ln in lines), joined)

        # --- 手写区与注入开关 ---
        saved = habits.set_manual("## 我的规矩\n\n- 改完必须跑一遍验证\n- 只改 lims，不动测试")
        check("手写习惯进提示词行", any("改完必须跑一遍验证" in ln for ln in saved["lines"]))
        block = habits.prompt_block()
        check("提示词小节带「以当前指令为准」的说明",
              "## 用户习惯" in block and "以当前指令为准" in block)
        task_row = repo.get_task(int(task["id"]))
        pack = runner._context_pack(task_row, [], [], tmp)
        check("执行台的上下文包带上了习惯", "## 用户习惯" in pack and "只改 lims" in pack)
        check("进提示词的行数有上限", len(habits.prompt_lines()) <= habits.MAX_LINES)

        habits.set_inject(False)
        check("关掉注入后提示词小节为空", habits.prompt_block() == "")
        check("关掉注入后上下文包不再带习惯", "## 用户习惯" not in runner._context_pack(task_row, [], [], tmp))
        check("关掉注入后记录照常", habits.status()["inject"] is False and habits.status()["md"])
        habits.set_inject(True)
        check("重新打开注入即恢复", "## 用户习惯" in habits.prompt_block())
        settings.habits_inject = False
        check("环境变量是硬闸：页面开关打不开", habits.prompt_block() == "" and habits.status()["locked"])
        settings.habits_inject = True

        # --- 整体关闭 ---
        settings.tree_enabled = False
        check("关闭后聊天树不再写", tree.append_chat("x", "y")["ok"] is False)
        check("关闭后运行树不再写", tree.write_run_tree(run_id)["ok"] is False)
        check("关闭后不再注入", habits.prompt_block() == "" and habits.maybe_refresh(force=True) is False)
        settings.tree_enabled = True

        # --- 提炼去抖：10 分钟内不重复 ---
        check("10 分钟内不重复提炼", habits.maybe_refresh() is False)
    finally:
        try:
            if space_id:
                spaces.delete_space(space_id, drop_index=False)
        except Exception:
            pass
        for key, value in old.items():
            setattr(settings, key, value)
        db_module.dbio.reset()
        habits._INJECT_CACHE.update(value=None, at=0.0)
        habits._DATA_CACHE.update(stamp=None, data=None)
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tree_dir, ignore_errors=True)

    passed = sum(1 for item in checks if item["ok"])
    return {
        "passed": passed,
        "total": len(checks),
        "ok": passed == len(checks),
        "checks": checks,
    }


def main() -> int:
    result = run()
    for item in result["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        detail = f"　{item['detail']}" if item["detail"] else ""
        print(f"[{mark}] {item['name']}{detail}")
    print(f"\n{result['passed']}/{result['total']} 通过")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
