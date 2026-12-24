"""Human-only choices for one run. No model, memo or batch approval fallback."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from pathlib import Path
import threading
import time

from workbench.config import settings


interactive = ContextVar("interactive_approval", default=False)
# 只执行用户看到的文件清单。审批和工具执行处于同一异步任务。
approved_moves = ContextVar("approved_moves", default=None)


class SwitchWorkspace(Exception):
    """Return from the read-only planning loop before opening the new worktree."""


def ask(w, tool, question, detail, choices, phase="act"):
    from workbench import runner

    w.check()
    options = [{"id": key, "label": label, "hint": hint, "approved": ok}
               for key, label, hint, ok in choices]
    question = runner._redact(question)
    detail = runner._redact(detail)
    seq = w.step("approve", "等待你确认 · " + question, detail, phase=phase, tool=tool)
    event = threading.Event()
    record = dict(run_id=w.run_id, seq=seq, tool=tool, kind="permission", reason=question,
                  detail=detail, options=options, event=event, decision=False,
                  created_at=time.time(), timeout=runner._APPROVE_TIMEOUT)
    with runner._APPROVALS_LOCK:
        runner._APPROVALS.setdefault(w.run_id, {})[seq] = record
    try:
        w.check()
        runner._await_approval(w.run_id, seq, event, record)
        w.check()
        if not record.get("decided"):
            w.step("warn", "确认超时，未授权", question, phase=phase, tool=tool, ok=False)
            return ""
        return (record.get("option") or {}).get("id", "")
    finally:
        with runner._APPROVALS_LOCK:
            pending = runner._APPROVALS.get(w.run_id, {})
            pending.pop(seq, None)
            if not pending:
                runner._APPROVALS.pop(w.run_id, None)


def _ask_in_thread(*args):
    from workbench import dbio
    try:
        return ask(*args)
    finally:
        dbio.close_thread_connections()


async def choose_workspace(w, root, ws_id, items):
    from workbench import gitflow, runner

    if (not getattr(w, "ask_workspace", False) or settings.permission_mode == "readonly"
            or not (root / ".git").exists() or gitflow._meta(ws_id)):
        return
    try:
        gitflow._repo(root)
        head = gitflow.git(root, "rev-parse", "HEAD")
        branch = gitflow.git(root, "branch", "--show-current") or "分离 HEAD"
        dirty = bool(gitflow.git(root, "status", "--porcelain"))
    except ValueError as exc:
        w.step("warn", "独立分支不可用", str(exc), phase="plan", ok=False)
        return
    first = next((i["text"] for i in items if i.get("kind") == "code"), "")
    detail = f"{root}\n{branch} · {head[:10]}\n" + ("当前目录有未提交改动。\n" if dirty else "")
    choice = await asyncio.to_thread(_ask_in_thread, w, "git_workspace", "即将修改代码，在哪里执行？",
        detail + first[:250], [
            ("branch", "新建独立分支", "从当前提交开始，不包含未提交改动。验证后再决定是否合并。", True),
            ("local", "在当前目录修改", "直接使用当前文件，保留现有工作区。", True),
            ("stop", "停止执行", "不写入代码。", False)], "plan")
    if choice not in {"branch", "local"}:
        raise runner._Cancelled()
    if gitflow.git(root, "rev-parse", "HEAD") != head:
        raise runner.RunError("等待确认时 HEAD 已变化，请重新执行")
    w.ask_workspace = False
    if choice == "branch":
        w.restored = items
        w.branch_base = head
        raise SwitchWorkspace()


def confirm_merge(w, ws_id, hashes):
    from workbench import gitflow
    info = gitflow._meta(ws_id)
    if not hashes or not info.get("parent") or settings.permission_mode == "readonly":
        return False
    detail = (f"{info['branch']} → {info['parent']}\n{info['root']}\n"
              f"已验证 {len(hashes)} 个文件\n" + "\n".join(list(hashes)[:20]))
    return ask(w, "git_merge", "验证已通过，要提交并合并到本地原分支吗？", detail, [
        ("keep", "保留独立分支", "不提交、不合并，稍后可在 Git 审查中处理。", False),
        ("merge", "提交并合并", "仅本地快进，不推送。原分支有改动时停止。", True)
    ], "report") == "merge"


async def authorize_tool(w, name, params, detail):
    question = "允许这次操作吗？"
    options = [("once", "仅允许这次", "只批准上面列出的这一步。", True)]
    if name == "computer":
        from workbench import computer
        try:
            action, = computer.validate([computer.Action(**{k: params.get(k, "")
                                         for k in ("op", "app", "target", "value")})])
        except ValueError as exc:
            w.step("warn", "电脑操作参数无效", str(exc), phase="act", ok=False)
            return False
        read = action.op in {"windows", "find", "inspect"}
        if read and getattr(w, "computer_read", False):
            return True
        question = "允许操作这台 Mac 吗？"
        detail = computer.describe(action)
        if params.get("reason"):
            detail += "\n申请原因：" + str(params["reason"])[:240]
        if action.op in computer.FILES:
            detail += f"\n工作目录：{w.root}"
        if action.op == "organize":
            try:
                moves = computer.prepare_files([action], Path(w.root))
            except (ValueError, OSError) as exc:
                w.step("warn", "无法整理文件", str(exc), phase="act", ok=False)
                return False
            detail += "\n" + "\n".join(computer.describe(a) for a in moves)
        if read:
            options.append(("view", "本次运行允许查看", "仅限列出窗口、查看控件和查找文件。其他操作仍需确认。", True))
        else:
            detail += "\n这是对真实电脑的操作，可能立即生效。"
    elif name == "web_search":
        question = "允许将这条查询发送给搜索服务吗？"
        detail = "搜索内容：" + str(params.get("query") or "") + "\n服务：" + str(params.get("search_url") or "DuckDuckGo")
    elif name == "web_fetch":
        question = "允许访问这个网页吗？"
        detail = str(params.get("url") or "")
    elif name == "project_terminal":
        question = "允许在断网临时副本执行这条命令吗？"
    elif name.startswith("mcp__"):
        question = "允许调用外部工具吗？"
    options.append(("deny", "拒绝这次", "不执行此操作，返回任务尝试其他办法。", False))
    choice = await asyncio.to_thread(_ask_in_thread, w, name, question, detail, options)
    if name == "computer" and action.op == "organize" and choice == "once":
        approved_moves.set((w.run_id, Path(w.root), moves))
    if choice == "view":
        w.computer_read = True
    return choice in {"once", "view"}
