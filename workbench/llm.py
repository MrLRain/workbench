"""OpenAI 兼容客户端兼容层：流式工具调用碎片归位。

部分兼容端点（DeepSeek 实测）流式返回的 tool_calls 碎片有怪癖：续片缺
index（None），或 index 逐片递增。openharness 0.1.9 按 index 分桶累加
arguments，这两种怪癖会把同一次调用的参数拆散：主桶只剩开头几个字符，
JSON 解析失败被静默置成 {}，工具层于是报「path/content Field required」
这类误导校验错（run_steps 里 run 35/38/41 反复出现）。

这里包装 chat.completions.create 返回的流，在碎片交给上游累加逻辑之前
把 index 归位；流结束时若 arguments 仍解析不成 JSON，把原文与
finish_reason 记进日志，便于区分输出截断和协议怪癖。不改第三方包源码。
"""

from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator, Awaitable, Callable

from openharness.api.openai_client import OpenAICompatibleClient

log = logging.getLogger(__name__)


async def normalize_tool_stream(stream: AsyncIterator[Any]) -> AsyncIterator[Any]:
    """逐 chunk 透传，只修正 tool_calls 碎片的 index 归属。"""
    active: int | None = None
    active_id = ""
    seen: set[int] = set()
    raw: dict[int, dict[str, str]] = {}
    finish = ""
    async for chunk in stream:
        choices = getattr(chunk, "choices", None) or []
        if choices:
            choice = choices[0]
            if getattr(choice, "finish_reason", None):
                finish = choice.finish_reason
            delta = getattr(choice, "delta", None)
            for tc in getattr(delta, "tool_calls", None) or []:
                idx = tc.index
                head = bool(tc.id or (tc.function and tc.function.name))
                if tc.id and active_id and tc.id == active_id:
                    target = active
                elif idx is not None and (idx in seen or head):
                    target = idx
                elif active is not None:
                    target = active
                else:
                    target = idx if idx is not None else 0
                tc.index = target
                seen.add(target)
                if head:
                    active, active_id = target, tc.id or active_id
                entry = raw.setdefault(target, {"name": "", "args": ""})
                if tc.function:
                    if tc.function.name:
                        entry["name"] = tc.function.name
                    if tc.function.arguments:
                        entry["args"] += tc.function.arguments
        yield chunk
    for entry in raw.values():
        if not entry["name"]:
            continue
        try:
            json.loads(entry["args"] or "")
        except (json.JSONDecodeError, TypeError):
            log.warning(
                "工具参数不是合法 JSON：tool=%s finish=%s bytes=%d raw=%.400s",
                entry["name"], finish or "?", len(entry["args"]), entry["args"],
            )


def wrap_create(create: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        stream = await create(*args, **kwargs)
        if kwargs.get("stream"):
            return normalize_tool_stream(stream)
        return stream

    return wrapped


class CompatOpenAIClient(OpenAICompatibleClient):
    """OpenAICompatibleClient + 流式工具碎片归位（见模块 docstring）。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        completions = self._client.chat.completions
        completions.create = wrap_create(completions.create)


_ORPHAN_NOTE = "（该工具调用因中断或轮次用尽未执行，没有结果；如仍需要请重新发起）"


def repair_tool_pairs(messages: list[Any]) -> tuple[list[Any], int]:
    """给中断遗留的孤儿 tool_calls 补配对结果，返回 (修复后的历史, 补的条数)。

    上游在 assistant 消息落历史后、工具执行前就快照（query.py:800-801），
    中断/异常会让历史留下无 tool_result 配对的 tool_calls，下一次提交直接
    被 OpenAI 兼容端点拒 400。这里在提交前把缺口补成显式「未执行」结果。
    """
    from openharness.engine.messages import ConversationMessage, ToolResultBlock

    def synth(ids: list[str]) -> Any:
        return ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(tool_use_id=i, content=_ORPHAN_NOTE, is_error=True)
                for i in ids
            ],
        )

    out: list[Any] = []
    fixed = 0
    for i, msg in enumerate(messages):
        out.append(msg)
        if msg.role != "assistant" or not msg.tool_uses:
            continue
        nxt = messages[i + 1] if i + 1 < len(messages) else None
        have = set()
        if nxt is not None and nxt.role == "user":
            have = {
                b.tool_use_id for b in nxt.content if isinstance(b, ToolResultBlock)
            }
        missing = [tu.id for tu in msg.tool_uses if tu.id not in have]
        if missing:
            out.append(synth(missing))
            fixed += len(missing)
    return out, fixed


# 上游 get_context_window 只认 claude 系，其余一律 200k：deepseek 实际 64k，
# 主动压缩阈值因此永远晚于真实溢出。这里给 QueryEngine 显式传真实窗口。
_MODEL_WINDOWS: tuple[tuple[str, int], ...] = (
    ("deepseek", 64_000),
    ("moonshot", 128_000),
    ("kimi", 128_000),
    ("glm", 128_000),
    ("qwen", 128_000),
    ("gpt-4o", 128_000),
    ("gpt-4.1", 1_000_000),
    ("claude", 200_000),
)


def context_window_for(model: str) -> int:
    m = (model or "").lower()
    for key, win in _MODEL_WINDOWS:
        if key in m:
            return win
    return 128_000


def install_token_patch() -> None:
    """把中文感知估算接进上游压缩账本（原 (len+3)//4 对中文低估 3–5 倍）。

    上游账本还会再乘 4/3 padding，方向偏保守（压缩触发更早），可接受。
    """
    from openharness import services as _svc
    from openharness.services import compact as _compact
    from openharness.services import token_estimation as _te

    from workbench.tokens import estimate_tokens

    _te.estimate_tokens = estimate_tokens
    _svc.estimate_tokens = estimate_tokens
    _compact.estimate_tokens = estimate_tokens


install_token_patch()