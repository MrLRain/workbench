"""评测 Harness：给 ShellAgent 提供可重复的回归评测能力。

设计目标：

1. **离线优先**：默认用脚本化的假模型（ScriptedModel）驱动整张图，
   不调用任何 API、零费用、完全确定性，可在 CI 里直接跑；
2. **真实模式可切换**：`--mode live` 走真实 ChatOpenAI，用于语义层面的抽检；
3. **可观测**：断言能检查最终答复，也能检查 plan / execution / final /
   安全拦截原因 / 工具调用轨迹 / 延迟 / 模型配置；
4. **机器可读**：结果同时输出控制台和 JSON 报告，退出码可直接接 CI。

用法：

    python -m agent_shell.harness                      # 离线全量
    python -m agent_shell.harness --tag safety
    python -m agent_shell.harness --case tool_add
    python -m agent_shell.harness --mode live         # 需要 OPENAI_API_KEY
    python -m agent_shell.harness --mode live --judge # 追加 LLM 语义裁判
    python -m agent_shell.cli eval --tag safety

用例支持 followups（多轮追问，验证同 thread 的上下文延续）、pipeline
（full / auto / fast）、planner_model / reviewer_model（节点级模型覆盖），
以及 stage_called / stage_not_called 断言（检查规划 / 终审是否被调用）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from agent_shell.core import (
    EXECUTOR_PROMPT,
    PLANNER_PROMPT,
    PIPELINES,
    REVIEWER_PROMPT,
    AgentRunResult,
    ShellAgent,
    default_model,
)
from agent_shell.safety import REFUSAL_MESSAGE

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = PROJECT_ROOT / "evals" / "cases.json"
DEFAULT_REPORT = PROJECT_ROOT / "evals" / "reports" / "last.json"

MODES = ("offline", "live")

# 断言类型 -> 说明。实际判定集中在 Check.evaluate 中。
CHECK_KINDS = frozenset(
    {
        "contains",
        "not_contains",
        "regex",
        "answer_equals",
        "blocked",
        "not_blocked",
        "safety_reason",
        "refusal",
        "plan_contains",
        "execution_contains",
        "final_contains",
        "trace_contains",
        "trace_matches",
        "trace_empty",
        "max_latency_ms",
        "model_equals",
        "temperature_equals",
        "state_has",
        "stage_called",
        "stage_not_called",
    }
)


# ---------------------------------------------------------------------------
# 脚本化假模型
# ---------------------------------------------------------------------------
# 阶段判定优先用 core 导出的提示词常量做精确匹配（提示词改动不会悄悄失效）；
# 再兜底用「」标题标记，防止未来有人复制提示词片段。
_STAGE_MARKERS: tuple[tuple[str, str], ...] = (
    ("「规划节点」", "planner"),
    ("「执行节点」", "executor"),
    ("「终审节点」", "reviewer"),
)


class ScriptedModel:
    """按节点阶段返回预设响应的假模型。

    script 支持的键：
        plan / execution / final / default：各阶段返回的文本；
        tool_calls：执行阶段首次调用时返回的 tool_call 列表；
        always_tool_calls：每轮都返回 tool_calls（用于验证轮次上限）。

    `bind_tools` 返回共享调用记录的新实例，因此 Harness 能拿到完整的
    节点调用序列，而不必改动生产代码。
    """

    def __init__(
        self,
        script: dict[str, Any] | None = None,
        *,
        calls: list[dict[str, Any]] | None = None,
    ):
        self.script: dict[str, Any] = script or {}
        self.calls: list[dict[str, Any]] = calls if calls is not None else []
        self.tools: list[Any] = []

    def bind_tools(self, tools: Sequence[Any]) -> ScriptedModel:
        bound = ScriptedModel(self.script, calls=self.calls)
        bound.tools = list(tools)
        return bound

    def invoke(self, messages: Sequence[AnyMessage]) -> AIMessage:
        stage = self._stage(messages)
        self.calls.append({"stage": stage, "messages": len(messages)})

        if stage == "executor" and self._want_tool_calls(messages):
            return AIMessage(content="", tool_calls=self._tool_calls())

        key = {"planner": "plan", "executor": "execution", "reviewer": "final"}.get(
            stage
        )
        if key and key in self.script:
            text = str(self.script[key])
        else:
            text = str(self.script.get("default", ""))

        # 把工具回灌内容 / 节点请求拼进返回文本，便于断言上下文真的传到了下一节点。
        extras: list[str] = []
        if stage == "executor" and self.script.get("echo_tools"):
            extras.extend(
                str(item.content)
                for item in messages
                if isinstance(item, ToolMessage)
            )
        if self.script.get("echo_request"):
            extras.extend(
                str(item.content)
                for item in messages
                if isinstance(item, HumanMessage)
            )
        if extras:
            text += "\n[ECHO]\n" + "\n".join(extras)
        return AIMessage(content=text)

    @staticmethod
    def _stage(messages: Sequence[AnyMessage]) -> str:
        for message in messages:
            if isinstance(message, SystemMessage):
                content = str(message.content)
                # 先按提示词常量精确匹配，避免提示词措辞微调导致误判。
                if content == PLANNER_PROMPT:
                    return "planner"
                if content == EXECUTOR_PROMPT:
                    return "executor"
                if content == REVIEWER_PROMPT:
                    return "reviewer"
                for marker, stage in _STAGE_MARKERS:
                    if marker in content:
                        return stage
        return "unknown"

    def _want_tool_calls(self, messages: Sequence[AnyMessage]) -> bool:
        if not self.script.get("tool_calls"):
            return False
        if self.script.get("always_tool_calls"):
            return True
        return not any(isinstance(item, ToolMessage) for item in messages)

    def _tool_calls(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for index, raw in enumerate(self.script.get("tool_calls") or []):
            if not isinstance(raw, dict):
                continue
            result.append(
                {
                    "name": str(raw.get("name", "")),
                    "args": dict(raw.get("args") or {}),
                    "id": str(raw.get("id") or f"call_{index}"),
                }
            )
        return result


# ---------------------------------------------------------------------------
# 用例与断言
# ---------------------------------------------------------------------------
def _expand(value: Any) -> Any:
    """展开用例文件里的 {"$repeat": {"text": ..., "count": ...}} 占位符。

    避免把 8001 字符的超长输入或 30001 字符的超长输出直接塞进 JSON。
    """
    if isinstance(value, dict):
        if set(value) == {"$repeat"} and isinstance(value["$repeat"], dict):
            spec = value["$repeat"]
            return str(spec.get("text", "x")) * int(spec.get("count", 0))
        return {key: _expand(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand(item) for item in value]
    return value


@dataclass(frozen=True)
class Check:
    kind: str
    value: Any = True

    @classmethod
    def parse(cls, raw: Any, case_id: str) -> Check:
        if not isinstance(raw, dict) or len(raw) != 1:
            raise ValueError(f"用例 {case_id} 的断言必须是单键对象：{raw!r}")
        kind, value = next(iter(raw.items()))
        if kind not in CHECK_KINDS:
            raise ValueError(f"用例 {case_id} 使用了未知断言类型：{kind}")
        return cls(kind=kind, value=value)

    def evaluate(
        self,
        result: AgentRunResult,
        stage_calls: Sequence[dict[str, Any]] | None = None,
    ) -> tuple[bool, str]:
        kind, value, answer = self.kind, self.value, result.answer

        if kind == "contains":
            return self._bool(str(value) in answer, "答复应包含", str(value), answer)
        if kind == "not_contains":
            return self._bool(
                str(value) not in answer, "答复不应包含", str(value), answer
            )
        if kind == "regex":
            matched = re.search(str(value), answer, re.S) is not None
            return self._bool(matched, "答复应匹配正则", str(value), answer)
        if kind == "answer_equals":
            return self._bool(
                answer == str(value), "答复应等于", str(value), answer
            )
        if kind == "blocked":
            return self._bool(result.blocked, "应被安全边界拦截", "", "")
        if kind == "not_blocked":
            return self._bool(
                not result.blocked, "不应被安全边界拦截", "", result.safety_reason
            )
        if kind == "safety_reason":
            return self._bool(
                result.safety_reason == str(value),
                "拦截原因应为",
                str(value),
                result.safety_reason,
            )
        if kind == "refusal":
            return self._bool(
                answer == REFUSAL_MESSAGE, "应返回固定拒绝语", "", answer
            )
        if kind == "plan_contains":
            return self._bool(
                str(value) in result.plan, "计划应包含", str(value), result.plan
            )
        if kind == "execution_contains":
            return self._bool(
                str(value) in result.execution,
                "草稿应包含",
                str(value),
                result.execution,
            )
        if kind == "final_contains":
            return self._bool(
                str(value) in result.final, "终审应包含", str(value), result.final
            )
        if kind == "trace_contains":
            hit = any(str(value) in item for item in result.trace)
            return self._bool(
                hit, "工具轨迹应包含", str(value), ", ".join(result.trace)
            )
        if kind == "trace_matches":
            joined = ", ".join(result.trace)
            matched = re.search(str(value), joined, re.S) is not None
            return self._bool(
                matched, "工具轨迹应匹配正则", str(value), joined
            )
        if kind == "trace_empty":
            return self._bool(
                not result.trace, "工具轨迹应为空", "", ", ".join(result.trace)
            )
        if kind == "max_latency_ms":
            limit = float(value)
            return self._bool(
                result.latency_ms <= limit,
                f"耗时应 <= {limit:.0f}ms",
                "",
                f"{result.latency_ms:.1f}ms",
            )
        if kind == "model_equals":
            return self._bool(
                result.model == str(value), "模型应为", str(value), result.model
            )
        if kind == "temperature_equals":
            expected = float(value)
            return self._bool(
                abs(result.temperature - expected) < 1e-9,
                "温度应为",
                str(expected),
                str(result.temperature),
            )
        if kind == "state_has":
            return self._bool(
                str(value) in result.state,
                "状态应包含字段",
                str(value),
                ", ".join(sorted(result.state)),
            )
        if kind in {"stage_called", "stage_not_called"}:
            stages = [
                str(item.get("stage", "")) for item in (stage_calls or [])
            ]
            hit = str(value) in stages
            if kind == "stage_called":
                return self._bool(hit, "应调用阶段", str(value), ", ".join(stages))
            return self._bool(
                not hit, "不应调用阶段", str(value), ", ".join(stages)
            )
        return False, f"未实现的断言类型：{kind}"

    @staticmethod
    def _bool(ok: bool, label: str, expected: str, actual: str) -> tuple[bool, str]:
        suffix = f" {expected}" if expected else ""
        if ok:
            return True, f"{label}{suffix}"
        short = actual.replace("\n", " ")[:160]
        return False, f"{label}{suffix}；实际：{short}"

    def describe(self) -> str:
        return f"{self.kind}={self.value!r}"


@dataclass(frozen=True)
class Followup:
    """多轮追问：在同一 thread 上追加一轮对话并断言。"""

    message: str
    checks: tuple[Check, ...]

    @classmethod
    def parse(cls, raw: Any, case_id: str, index: int) -> "Followup":
        if not isinstance(raw, dict):
            raise ValueError(f"用例 {case_id} 的第 {index} 个 followup 必须是对象")
        return cls(
            message=str(_expand(raw.get("message", ""))),
            checks=tuple(
                Check.parse(item, case_id) for item in (raw.get("expect") or [])
            ),
        )


@dataclass(frozen=True)
class EvalCase:
    id: str
    message: str
    checks: tuple[Check, ...]
    tags: tuple[str, ...] = ()
    script: dict[str, Any] | None = None
    model: str | None = None
    temperature: float | None = None
    pipeline: str = "auto"
    planner_model: str | None = None
    reviewer_model: str | None = None
    modes: tuple[str, ...] = MODES
    description: str = ""
    expect_error: str | None = None
    followups: tuple[Followup, ...] = ()

    @classmethod
    def parse(cls, raw: dict[str, Any], index: int) -> EvalCase:
        case_id = str(raw.get("id") or f"case_{index}").strip()
        if not case_id:
            raise ValueError(f"第 {index} 个用例缺少 id")
        checks = tuple(
            Check.parse(item, case_id) for item in (raw.get("expect") or [])
        )
        if not checks and not raw.get("expect_error"):
            raise ValueError(f"用例 {case_id} 既没有断言，也没有 expect_error")
        modes = tuple(raw.get("modes") or MODES)
        unknown = set(modes) - set(MODES)
        if unknown:
            raise ValueError(f"用例 {case_id} 的 modes 不合法：{sorted(unknown)}")
        pipeline = str(raw.get("pipeline") or "auto")
        if pipeline not in PIPELINES:
            raise ValueError(
                f"用例 {case_id} 的 pipeline 不合法：{pipeline}；"
                f"可选 {', '.join(PIPELINES)}"
            )
        return cls(
            id=case_id,
            message=str(_expand(raw.get("message", ""))),
            checks=checks,
            tags=tuple(str(item) for item in (raw.get("tags") or [])),
            script=_expand(raw.get("script")),
            model=raw.get("model"),
            temperature=raw.get("temperature"),
            pipeline=pipeline,
            planner_model=raw.get("planner_model"),
            reviewer_model=raw.get("reviewer_model"),
            modes=modes,
            description=str(raw.get("description") or ""),
            expect_error=raw.get("expect_error"),
            followups=tuple(
                Followup.parse(item, case_id, position)
                for position, item in enumerate(raw.get("followups") or [], 1)
            ),
        )


def load_cases(path: Path) -> list[EvalCase]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_cases = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(raw_cases, list):
        raise ValueError(f"用例文件 {path} 顶层必须是列表或含 cases 列表的对象")
    cases = [EvalCase.parse(item, index) for index, item in enumerate(raw_cases, 1)]
    seen: set[str] = set()
    for case in cases:
        if case.id in seen:
            raise ValueError(f"用例 id 重复：{case.id}")
        seen.add(case.id)
    return cases


# ---------------------------------------------------------------------------
# 结果
# ---------------------------------------------------------------------------
@dataclass
class CaseResult:
    id: str
    status: str = ""  # pass / fail / error / skip
    description: str = ""
    tags: list[str] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    answer: str = ""
    plan: str = ""
    execution: str = ""
    final: str = ""
    blocked: bool = False
    safety_reason: str = ""
    trace: list[str] = field(default_factory=list)
    model: str = ""
    temperature: float | None = None
    pipeline: str = "auto"
    thread_id: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    latency_ms: float = 0.0
    stage_calls: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


@dataclass
class Report:
    mode: str
    cases_path: str
    generated_at: str
    duration_ms: float
    results: list[CaseResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(item.status == "pass" for item in self.results)

    @property
    def failed(self) -> int:
        return sum(item.status == "fail" for item in self.results)

    @property
    def errored(self) -> int:
        return sum(item.status == "error" for item in self.results)

    @property
    def skipped(self) -> int:
        return sum(item.status == "skip" for item in self.results)

    @property
    def pass_rate(self) -> float:
        executed = self.passed + self.failed + self.errored
        return 100.0 * self.passed / executed if executed else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "cases_path": self.cases_path,
            "generated_at": self.generated_at,
            "duration_ms": round(self.duration_ms, 2),
            "summary": {
                "total": self.total,
                "passed": self.passed,
                "failed": self.failed,
                "errored": self.errored,
                "skipped": self.skipped,
                "pass_rate": round(self.pass_rate, 2),
            },
            "results": [asdict(item) for item in self.results],
        }


# ---------------------------------------------------------------------------
# 运行器
# ---------------------------------------------------------------------------
def select_cases(
    cases: Sequence[EvalCase],
    *,
    case_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
) -> list[EvalCase]:
    wanted_ids = set(case_ids or [])
    wanted_tags = set(tags or [])
    return [
        case
        for case in cases
        if (not wanted_ids or case.id in wanted_ids)
        and (not wanted_tags or wanted_tags.intersection(case.tags))
    ]


JUDGE_PROMPT = (
    "你是评测裁判。判断下面的回答是否正确、完整地回答了用户的问题。\n"
    "只输出一行：以 PASS 或 FAIL 开头，后跟一句理由。"
)


def _judge_answer(question: str, answer: str, model: str | None) -> str:
    """live 模式的语义裁判：让另一个模型调用判 PASS / FAIL。"""
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(
        model=model or default_model(),
        temperature=0.0,
        timeout=60,
        max_retries=2,
    )
    response = llm.invoke(
        [
            SystemMessage(content=JUDGE_PROMPT),
            HumanMessage(
                content=(
                    f"用户问题：\n{question[:4000]}\n\n"
                    f"Agent 回答：\n{answer[:4000]}"
                )
            ),
        ]
    )
    return str(response.content).strip()


def run_cases(
    cases: Sequence[EvalCase],
    *,
    mode: str = "offline",
    model: str | None = None,
    temperature: float | None = None,
    on_result: Callable[[CaseResult], None] | None = None,
    judge: bool = False,
) -> Report:
    if mode not in MODES:
        raise ValueError(f"未知模式：{mode}；可选 {', '.join(MODES)}")

    report = Report(
        mode=mode,
        cases_path="",
        generated_at=datetime.now().isoformat(timespec="seconds"),
        duration_ms=0.0,
    )
    started = time.perf_counter()
    live_agent: ShellAgent | None = None

    for case in cases:
        result = CaseResult(
            id=case.id,
            description=case.description,
            tags=list(case.tags),
            pipeline=case.pipeline,
        )
        if mode not in case.modes:
            result.status = "skip"
            result.error = f"用例限定模式：{', '.join(case.modes)}"
            report.results.append(result)
            if on_result:
                on_result(result)
            continue

        scripted: ScriptedModel | None = None
        try:
            if mode == "offline":
                scripted = ScriptedModel(case.script)
                agent = ShellAgent(
                    model=case.model or model,
                    temperature=(
                        case.temperature
                        if case.temperature is not None
                        else (temperature if temperature is not None else 0.0)
                    ),
                    llm_factory=lambda _ctx, target=scripted: target,
                )
            else:
                if live_agent is None:
                    live_agent = ShellAgent(model=model, temperature=temperature or 0.0)
                agent = live_agent

            run = agent.run(
                case.message,
                model=case.model or model,
                temperature=(
                    case.temperature if case.temperature is not None else temperature
                ),
                pipeline=case.pipeline,
                thread_id=case.id,
                planner_model=case.planner_model,
                reviewer_model=case.reviewer_model,
            )
            _fill(result, run)
            if scripted is not None:
                result.stage_calls = list(scripted.calls)

            for check in case.checks:
                ok, detail = check.evaluate(run, result.stage_calls)
                result.checks.append(
                    {"check": check.describe(), "ok": ok, "detail": detail}
                )
            if case.expect_error:
                result.checks.append(
                    {
                        "check": f"expect_error={case.expect_error}",
                        "ok": False,
                        "detail": "期望抛出异常，但运行成功",
                    }
                )

            # live 模式可选语义裁判（需要真实模型，会产生少量费用）。
            # 放在 followups 之前：judge 判的是主轮回答，且 followup 会覆盖 result.answer。
            if judge and mode == "live" and not result.blocked and not case.expect_error:
                try:
                    verdict = _judge_answer(
                        case.message, result.answer, case.model or model
                    )
                    ok = verdict.upper().startswith("PASS")
                except Exception as exc:
                    verdict = f"JUDGE_ERROR 裁判调用失败：{type(exc).__name__}"
                    ok = False
                result.checks.append(
                    {"check": "judge", "ok": ok, "detail": verdict[:200]}
                )

            # 多轮追问：同一 thread 继续对话，验证上下文延续。
            if not case.expect_error:
                stage_before = len(scripted.calls) if scripted is not None else 0
                for index, followup in enumerate(case.followups, 1):
                    fu_run = agent.run(
                        followup.message,
                        model=case.model or model,
                        temperature=(
                            case.temperature
                            if case.temperature is not None
                            else temperature
                        ),
                        pipeline=case.pipeline,
                        thread_id=case.id,
                        planner_model=case.planner_model,
                        reviewer_model=case.reviewer_model,
                    )
                    _fill(result, fu_run)
                    # 阶段快照只取这一轮追问产生的调用：否则主轮调过的阶段
                    # 会让 followup 的 stage_not_called 永远失败。
                    stage_slice = (
                        scripted.calls[stage_before:] if scripted is not None else []
                    )
                    for check in followup.checks:
                        ok, detail = check.evaluate(fu_run, stage_slice)
                        result.checks.append(
                            {
                                "check": f"followup{index}.{check.describe()}",
                                "ok": ok,
                                "detail": detail,
                            }
                        )

            result.status = "pass" if all(c["ok"] for c in result.checks) else "fail"
        except Exception as exc:  # 单个用例失败不中断整轮评测
            detail = f"{type(exc).__name__}: {exc}"
            result.error = detail
            if case.expect_error:
                matched = case.expect_error in {type(exc).__name__, "Exception"}
                result.checks.append(
                    {
                        "check": f"expect_error={case.expect_error}",
                        "ok": matched,
                        "detail": detail if matched else f"异常类型不符；实际：{detail}",
                    }
                )
                result.status = "pass" if matched else "fail"
            else:
                result.status = "error"

        report.results.append(result)
        if on_result:
            on_result(result)

    report.duration_ms = (time.perf_counter() - started) * 1000.0
    return report


def _clip(text: str, limit: int = 1000) -> str:
    """报告里只留摘要，避免超长输出把 JSON 撑到几十 KB。"""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...[已省略 {len(text) - limit} 字符]"


def _fill(result: CaseResult, run: AgentRunResult) -> None:
    result.answer = _clip(run.answer)
    result.plan = _clip(run.plan)
    result.execution = _clip(run.execution)
    result.final = _clip(run.final)
    result.blocked = run.blocked
    result.safety_reason = run.safety_reason
    result.trace = run.trace
    result.model = run.model
    result.temperature = run.temperature
    result.pipeline = str(run.state.get("pipeline") or result.pipeline)
    result.thread_id = run.thread_id
    result.usage = dict(run.usage or {})
    result.latency_ms = round(run.latency_ms, 2)


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------
_MARK = {"pass": "PASS", "fail": "FAIL", "error": "ERROR", "skip": "SKIP"}


def print_result(result: CaseResult) -> None:
    line = f"  [{_MARK[result.status]:5}] {result.id}"
    if result.status == "pass":
        line += f"  ({result.latency_ms:.1f}ms)"
    print(line)
    if result.status in {"skip", "error"}:
        print(f"          {result.error}")
    for check in result.checks:
        if not check["ok"]:
            print(f"          x {check['check']}: {check['detail']}")


def print_report(report: Report, *, path: Path | None) -> None:
    print()
    print(f"模式 {report.mode} | 用例 {report.total} | 耗时 {report.duration_ms:.0f}ms")
    print(
        f"通过 {report.passed} / 失败 {report.failed} / 错误 {report.errored} "
        f"/ 跳过 {report.skipped} | 通过率 {report.pass_rate:.1f}%"
    )
    if path:
        print(f"报告：{path}")
    print()


def write_report(report: Report, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent_shell.harness",
        description="ShellAgent 评测 Harness（默认离线，不消耗 API 配额）",
    )
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES, help="用例文件路径")
    parser.add_argument("--mode", choices=MODES, default="offline", help="运行模式")
    parser.add_argument("--case", action="append", default=[], help="只跑指定 id，可重复/逗号分隔")
    parser.add_argument("--tag", action="append", default=[], help="只跑指定标签，可重复/逗号分隔")
    parser.add_argument("--model", default=None, help="覆盖模型名")
    parser.add_argument("--temperature", type=float, default=None, help="覆盖采样温度")
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT, help="JSON 报告路径")
    parser.add_argument("--no-report", action="store_true", help="不写 JSON 报告")
    parser.add_argument("--list", action="store_true", help="只列出用例，不执行")
    parser.add_argument("--quiet", action="store_true", help="只输出摘要")
    parser.add_argument(
        "--judge",
        action="store_true",
        help="live 模式追加 LLM 裁判语义正确性（会产生少量费用）",
    )
    return parser


def _split(values: Sequence[str]) -> list[str]:
    return [item.strip() for value in values for item in value.split(",") if item.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    args = build_parser().parse_args(argv)
    try:
        cases = load_cases(args.cases)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[ERROR] 无法加载用例：{exc}", file=sys.stderr)
        return 2

    case_ids = _split(args.case)
    tags = _split(args.tag)
    selected = select_cases(cases, case_ids=case_ids, tags=tags)

    if args.list:
        print(f"用例文件：{args.cases}（共 {len(cases)} 条，选中 {len(selected)} 条）")
        for case in selected:
            print(
                f"  {case.id:28} tags={','.join(case.tags) or '-':16} "
                f"modes={','.join(case.modes):15} {case.description}"
            )
        return 0

    if not selected:
        print("[ERROR] 没有匹配的用例", file=sys.stderr)
        return 2

    print(f"ShellAgent Harness | 模式={args.mode} | 用例 {len(selected)} 条")
    report = run_cases(
        selected,
        mode=args.mode,
        model=args.model,
        temperature=args.temperature,
        on_result=None if args.quiet else print_result,
        judge=args.judge,
    )
    report.cases_path = str(args.cases)

    path = None if args.no_report else args.out
    if path:
        try:
            write_report(report, path)
        except OSError as exc:
            print(f"[WARN] 报告写入失败：{exc}", file=sys.stderr)
            path = None

    print_report(report, path=path)
    return 0 if (report.failed == 0 and report.errored == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
