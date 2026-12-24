"""把 Mac 电脑操作包装成运行主体（执行台 / 灵活调用）可调用的 OpenHarness 工具。

与桌面版入口（computer.run）的差异：桌面版在单次调用内完成「解析 → 原生确认
→ 逐步执行」，强依赖 pywebview 窗口；运行主体没有原生弹窗，改为三层授权：

1. 执行台和灵活调用按需申请，每次真实操作前走人工确认，查看类可授权到运行结束。
2. 单独的聊天 API 仍按调用方显式设置注入工具。
3. **写操作预算**：每次运行 / 会话最多 8 次写操作，与桌面版 8 步上限对齐。

文件操作的工作目录是运行上下文（代码空间根），复用 computer._safe 的越界 /
隐藏文件 / 符号链接 / 不覆盖守卫；每步审计 ``computer_<op>``，与桌面版同一套
审计名。敏感输入保护（AXSecureTextField 跳过）沿用 mac_control。
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any, Literal

from openharness.tools.base import BaseTool
from pydantic import BaseModel, ConfigDict, Field

from workbench import computer
from workbench.tools import _fail, _ok

# 这些操作不消耗写预算。实际运行时联网搜索仍需逐次确认。
READ_OPS = frozenset(computer.READ) | {"inspect", "search"}
WRITE_LIMIT = 8

_WRITE_USED: dict[str, int] = {}
_WRITE_LOCK = threading.Lock()


def available() -> bool:
    """电脑操作是否可用（当前只有 macOS）。供 capabilities 和运行工具注册使用。"""
    return sys.platform == "darwin"


def budget_key(context: Any) -> str:
    """写预算的键：运行按 run_id，聊天按会话。"""
    meta = getattr(context, "metadata", None) or {}
    run_id = meta.get("run_id")
    if run_id:
        return f"run:{run_id}"
    return chat_budget_key(meta.get("session_id"))


def chat_budget_key(session_id: str | None) -> str:
    """聊天写预算键的统一归一化（engine.reset 与 budget_key 必须共用，否则
    空 session_id 时 reset 永远打不中，预算跨会话共享耗尽）。"""
    return f"session:{(session_id or '').strip() or 'chat'}"


def reset_computer_budget(key: str) -> None:
    """清空某个键的写预算（每轮聊天开始 / 每次运行收尾调用）。"""
    with _WRITE_LOCK:
        _WRITE_USED.pop(key, None)


def _consume_write(key: str) -> tuple[bool, int]:
    with _WRITE_LOCK:
        used = _WRITE_USED.get(key, 0)
        if used >= WRITE_LIMIT:
            return False, used
        _WRITE_USED[key] = used + 1
        return True, used + 1


class ComputerInput(BaseModel):
    reason: str = Field(default="", max_length=240, description="说明此次操作的目的，供用户审批")
    model_config = ConfigDict(extra="forbid")
    op: Literal[
        "windows", "open", "browse", "search", "inspect", "click", "type", "fill",
        "key", "find", "mkdir", "move", "organize",
    ]
    app: str = Field(default="", max_length=32, description="受支持的应用名，例如 Safari、Chrome、文本编辑、备忘录")
    value: str = Field(default="", max_length=280, description="操作内容：网址 / 搜索词 / 要输入的文字 / 控件名 / 文件名等")
    target: str = Field(default="", max_length=140, description="fill 的表单字段名，或 move 的目标相对路径")


class ComputerTool(BaseTool):
    name = "computer"
    description = (
        "操作这台 Mac（仅 macOS，运行中按需申请授权）。操作类型 op："
        "windows 列出窗口；open 打开应用；inspect 查看应用可用控件；click 按控件名点击；"
        "type 向当前焦点输入文字；fill 按 target 字段名填写 value；key 按快捷键"
        "（tab/esc/enter/cmd+a/cmd+f/cmd+n/cmd+t/cmd+l/cmd+z/cmd+s/cmd+r/方向键）；"
        "browse 访问 http(s) 网址；search 必应搜索；find 按文件名查找；mkdir 新建文件夹；"
        "move 移动文件（保留扩展名）；organize 按类型整理目录。"
        "文件操作相对当前工作目录（代码空间根），受边界与不覆盖保护；"
        "写操作每次运行最多 8 次。不要输入密码或验证码类内容。"
    )
    input_model = ComputerInput
    capability = "write"

    def is_read_only(self, arguments: BaseModel | dict) -> bool:
        try:
            args = arguments if isinstance(arguments, ComputerInput) else ComputerInput.model_validate(arguments)
            return args.op in READ_OPS
        except Exception:
            return False

    async def execute(self, arguments: BaseModel | dict, context: Any) -> Any:
        if not available():
            return _fail("电脑操作仅支持 macOS。")
        args = arguments if isinstance(arguments, ComputerInput) else ComputerInput.model_validate(arguments)
        try:
            (action,) = computer.validate([computer.Action(op=args.op, app=args.app, value=args.value, target=args.target)])
        except ValueError as exc:
            return _fail(str(exc))

        meta = getattr(context, "metadata", None) or {}
        is_run_context = bool(meta.get("run_id"))
        # 高风险文件变更（移动 / 整理 / 新建目录）只在运行上下文可用——那边有
        # run_permissions 人工确认与审批卡；聊天 / 灵活调用勾选只覆盖查看与
        # UI 类操作，避免无人值守地变更本机文件。
        if action.op in ("move", "organize", "mkdir") and not is_run_context:
            return _fail("聊天模式下不能移动 / 整理 / 新建文件；请在「执行台」对该任务"
                         "发起实际执行（可带补充指令），那边会挂审批卡确认。")

        key = budget_key(context)
        if action.op not in READ_OPS:
            allowed, used = _consume_write(key)
            if not allowed:
                return _fail(f"本次运行的电脑写操作已达上限 {WRITE_LIMIT} 次，剩余需求请拆分到下一次运行。")

        root = Path(str(getattr(context, "cwd", "") or "") or Path.cwd())
        results: list[str] = []
        try:
            if action.op in computer.FILES:
                actions = [action]
                if action.op == "organize":
                    from workbench.run_permissions import approved_moves
                    snapshot = approved_moves.get()
                    approved_moves.set(None)
                    if not snapshot or snapshot[:2] != (context.metadata.get("run_id"), root):
                        return _fail("缺少本次整理文件的确认，请重新申请。")
                    actions = snapshot[2]
                prepared = computer.prepare_files(actions, root)
                if action.op == "organize":
                    results.append(f"整理计划 {len(prepared)} 个文件移动")
                for a in prepared:
                    try:
                        results.append(computer.file_action(root, a))
                    except Exception:
                        computer._audit(a, False, "停止", actor="computer")
                        raise
                    computer._audit(a, True, "完成", actor="computer")
            else:
                from workbench import mac_control

                output = mac_control.perform(action, computer.APPS, computer.KEYS, previous="")
                computer._audit(action, True, "完成", actor="computer")
                results.append(output or computer.describe(action))
        except Exception as exc:
            name = type(exc).__name__
            hint = str(exc)[:200]
            return _fail(f"电脑操作中断（{name}）{'：' + hint if hint else ''}；"
                         "请检查目标应用是否在前台、系统是否已授予辅助功能权限"
                         "（系统设置 → 隐私与安全性 → 辅助功能）。")
        return _ok("\n".join(r for r in results if r) or computer.describe(action))


def computer_tools() -> list[Any]:
    """per-run 注入用的工具实例列表（不进全局注册表）。"""
    return [ComputerTool()]
