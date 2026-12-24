"""流式工具碎片归位自测：假 chunk 流，全程离线。

    python -m workbench.llm_selftest

覆盖：标准流 / 续片缺 index / 续片 index 递增 / 并行调用 / 截断 JSON 不炸、
孤儿配对修复、schema 缓存、上下文窗口 / 中文估算、波次路由（临时库）。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

from workbench import llm


def _tc(index: int | None, id: str | None = None, name: str | None = None,
        args: str | None = None) -> Any:
    fn = NS(name=name, arguments=args) if (name is not None or args is not None) else None
    return NS(index=index, id=id, function=fn)


def _chunk(tcs: list[Any] | None = None, finish: str | None = None) -> Any:
    return NS(choices=[NS(delta=NS(content=None, tool_calls=tcs), finish_reason=finish)],
              usage=None)


def _stream(chunks: list[Any]) -> Any:
    async def gen() -> Any:
        for c in chunks:
            yield c
    return gen()


async def _collect(chunks: list[Any]) -> dict[str, Any]:
    from openharness.api.client import ApiMessageCompleteEvent, ApiMessageRequest
    from openharness.engine.messages import ConversationMessage, TextBlock

    client = llm.CompatOpenAIClient(api_key="selftest")

    async def fake_create(**kwargs: Any) -> Any:
        return _stream(chunks)

    client._client.chat.completions.create = llm.wrap_create(fake_create)
    req = ApiMessageRequest(
        model="selftest",
        messages=[ConversationMessage(role="user", content=[TextBlock(text="hi")])],
    )
    out: dict[str, Any] = {}
    async for ev in client._stream_once(req):
        if isinstance(ev, ApiMessageCompleteEvent):
            for block in ev.message.content:
                if hasattr(block, "input"):
                    out[block.name] = block.input
    return out


def run() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    head = _tc(0, id="call_1", name="code_write", args='{"path": ')
    tail = '"a.md", "content": "hello"}'

    cases: list[tuple[str, list[Any], dict[str, Any]]] = [
        ("标准流", [
            _chunk([head]), _chunk([_tc(0, args=tail)]), _chunk(finish="tool_calls"),
        ], {"code_write": {"path": "a.md", "content": "hello"}}),
        ("续片缺 index", [
            _chunk([head]), _chunk([_tc(None, args=tail)]), _chunk(finish="tool_calls"),
        ], {"code_write": {"path": "a.md", "content": "hello"}}),
        ("续片 index 递增", [
            _chunk([head]),
            _chunk([_tc(1, args='"a.md", ')]),
            _chunk([_tc(2, args='"content": "hello"}')]),
            _chunk(finish="tool_calls"),
        ], {"code_write": {"path": "a.md", "content": "hello"}}),
        ("并行调用", [
            _chunk([head, _tc(1, id="call_2", name="code_read", args='{"path": ')]),
            _chunk([_tc(0, args=tail), _tc(1, args='"b.md"}')]),
            _chunk(finish="tool_calls"),
        ], {"code_write": {"path": "a.md", "content": "hello"},
            "code_read": {"path": "b.md"}}),
        ("截断 JSON 不炸", [
            _chunk([head]), _chunk([_tc(0, args='"a.md", "content": "hel')]),
            _chunk(finish="length"),
        ], {"code_write": {}}),
    ]
    for name, chunks, expect in cases:
        got = asyncio.run(_collect(chunks))
        check(name, got == expect, f"got={got}" if got != expect else "")

    from openharness.engine.messages import (
        ConversationMessage, TextBlock, ToolResultBlock, ToolUseBlock,
    )

    def asst(*ids: str) -> Any:
        return ConversationMessage(role="assistant", content=[
            ToolUseBlock(id=i, name="code_read", input={"path": "a"}) for i in ids
        ])

    def results(*ids: str) -> Any:
        return ConversationMessage(role="user", content=[
            ToolResultBlock(tool_use_id=i, content="ok") for i in ids
        ])

    user = ConversationMessage.from_user_text("下一条")
    paired = [user, asst("t1"), results("t1")]
    got, n = llm.repair_tool_pairs(paired)
    check("配对完整不动", n == 0 and len(got) == 3, f"n={n}")

    got, n = llm.repair_tool_pairs([asst("t1"), user])
    check("中段孤儿补配对", n == 1 and len(got) == 3
          and isinstance(got[1].content[0], ToolResultBlock)
          and got[1].content[0].tool_use_id == "t1" and got[2] is user, f"n={n}")

    got, n = llm.repair_tool_pairs([user, asst("t1", "t2")])
    check("尾部孤儿补两条", n == 2 and len(got) == 3
          and [b.tool_use_id for b in got[-1].content] == ["t1", "t2"], f"n={n}")

    got, n = llm.repair_tool_pairs([asst("t1", "t2"), results("t1"), user])
    check("部分结果补缺口", n == 1 and len(got) == 4
          and got[1].content[0].tool_use_id == "t2" and got[2].content[0].tool_use_id == "t1",
          f"n={n}")

    from pydantic import BaseModel

    from openharness.tools.base import BaseTool, ToolResult
    from workbench.tools import CachingToolRegistry

    class _NoArg(BaseModel):
        pass

    class _Dummy(BaseTool):
        name = "dummy"
        description = "d"
        input_model = _NoArg

        async def execute(self, arguments: Any, context: Any) -> ToolResult:
            return ToolResult(output="ok")

    reg = CachingToolRegistry()
    reg.register(_Dummy())
    s1 = reg.to_api_schema()
    check("schema 缓存命中", reg.to_api_schema() is s1)
    reg.register(_Dummy())
    check("注册后缓存失效", reg.to_api_schema() is not s1)

    check("deepseek 窗口认 64k", llm.context_window_for("deepseek-flash") == 64_000)
    check("未知窗口保守 128k", llm.context_window_for("mystery-x") == 128_000)
    from openharness.services import compact as _compact

    from workbench.tokens import estimate_tokens as _cjk_est
    check("压缩账本接中文估算", _compact.estimate_tokens is _cjk_est)
    zh = "校验结论：口径与实现一致，共十五条对照。" * 20
    check("中文估算高于字符四分之一", _cjk_est(zh) > len(zh) // 4)

    # ---- 波次路由：临时 SQLite，不碰线上库 ----
    from workbench import db as db_module
    from workbench import models
    from workbench.config import settings

    old_db, old_url = settings.db_path, settings.db_url
    old_cfg = os.environ.get("WORKBENCH_MODEL_CONFIG")
    tmp = Path(tempfile.mkdtemp(prefix="wb-wave-"))
    try:
        os.environ["WORKBENCH_MODEL_CONFIG"] = str(tmp / "model_config.json")
        settings.db_path = tmp / "wave.db"
        settings.db_url = ""
        db_module.dbio.reset()
        models._ready_gen = -1
        models.upsert_model({"key": "cheap", "model": "cheap-chat", "api_key": "k" * 24})
        models.upsert_model({"key": "mainx", "model": "main-chat", "api_key": "k" * 24,
                             "is_default": True})
        check("波次未配置回落默认", models.resolve_wave("search")["key"] == "mainx")
        models.set_wave("search", "cheap")
        check("波次配置生效且互不串", models.resolve_wave("search")["key"] == "cheap"
              and models.resolve_wave("plan")["key"] == "mainx")
        models.set_wave("summary", "cheap")
        check("波次映射只留合法波次", set(models.wave_map()) == {"search", "summary"})
        models.set_wave("exec", "cheap")
        models.set_wave("decision", "cheap")
        models.set_wave("review", "cheap")
        check("执行/决策/评审波次可配置",
              models.resolve_wave("exec")["key"] == "cheap"
              and models.resolve_wave("decision")["key"] == "cheap"
              and models.resolve_wave("review")["key"] == "cheap")
        models.set_wave("exec", "")
        models.set_wave("decision", "")
        models.set_wave("review", "")
        models.set_wave("search", "")
        check("波次清除回落默认", models.resolve_wave("search")["key"] == "mainx"
              and "search" not in models.wave_map())
        models.set_setting(models._SETTING_WAVES, '{"test": "cheap"}')
        check("旧测试波次迁移到执行", models.wave_map().get("exec") == "cheap")
        models.set_setting(models._SETTING_WAVES, "")
        for bad_wave, bad_key, label in (
            ("search", "nope", "波次拒绝不存在模型"),
            ("bogus", "cheap", "波次拒绝未知波次名"),
        ):
            try:
                models.set_wave(bad_wave, bad_key)
                check(label, False)
            except ValueError:
                check(label, True)
    finally:
        settings.db_path, settings.db_url = old_db, old_url
        if old_cfg is None:
            os.environ.pop("WORKBENCH_MODEL_CONFIG", None)
        else:
            os.environ["WORKBENCH_MODEL_CONFIG"] = old_cfg
        db_module.dbio.reset()
        models._ready_gen = -1
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for item in checks if item["ok"])
    return {"ok": passed == len(checks), "total": len(checks), "passed": passed,
            "checks": checks}


if __name__ == "__main__":
    result = run()
    for item in result["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        detail = f"　{item['detail']}" if item["detail"] else ""
        print(f"[{mark}] {item['name']}{detail}")
    print(f"\n{result['passed']}/{result['total']} 通过")
    raise SystemExit(0 if result["ok"] else 1)