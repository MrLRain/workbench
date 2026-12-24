"""核心套壳层：用 LangGraph 编排串行 Agent 流水线。

拓扑（严格串行，无环）：

    START -> safety_in -> planner -> executor -> reviewer -> safety_out -> END

- safety_in：安全边界 L1，命中高风险请求时直接结束；
- planner：只做任务拆解，不直接回答；
- executor：按计划执行，可在节点内部调用白名单工具；
- reviewer：基于计划与执行草稿生成最终答复；
- safety_out：密钥脱敏、长度保护，并写入最终 AIMessage。

模型不写死在图里，通过 LangGraph runtime context 传入。CLI / REST / MCP
以及 LangGraph Studio 都可以选择模型。
"""

from __future__ import annotations

import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, TypedDict

from dotenv import load_dotenv
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool, tool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field, field_validator

from agent_shell.safety import (
    REFUSAL_MESSAGE,
    TOOL_ALLOWLIST,
    check_input,
    sanitize_output,
)

load_dotenv(encoding="utf-8")

DEFAULT_MODEL_CATALOG = ("gpt-4o-mini", "gpt-4o", "gpt-4.1-mini")
MAX_TOOL_ROUNDS = 4
_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._:/@+-]{1,100}$")

# 流水线形态：full=固定三段全部执行；auto=允许执行器标记"草稿即终稿"跳过终审；
# fast=只跑执行节点（单次模型调用），规划与终审全部跳过。
PIPELINES = ("full", "auto", "fast")

# 多轮记忆下每个节点最多携带的最近消息条数（一轮对话约 2 条：用户输入 + 最终答复）。
MAX_HISTORY_MESSAGES = 20
# 图状态里保留的消息上限：超出部分用 RemoveMessage 修剪，防止 checkpointer
# 长会话下 messages 与 checkpoint 无限膨胀（REST 上等于远程内存 DoS）。
MAX_STATE_MESSAGES = 40
# 消息已修剪后 MemorySaver 仍会每个超级步存一份 checkpoint 版本且永不回收，
# 多轮会话下 storage 仍随轮次线性增长——按线程只保留最近这么多份版本。
CHECKPOINT_KEEP = 12
# 轨迹里工具结果的展示上限，防止大输出撑爆 state。
TRACE_CONTENT_CHARS = 200

# 规划节点判断"无需拆解"时的哨兵；执行节点判断"草稿即终稿"时的哨兵。
SIMPLE_PLAN_MARK = "无需计划"
FINAL_DRAFT_MARK = "[[FINAL]]"

PLANNER_PROMPT = """你是串行 Agent 流水线中的「规划节点」。
你的唯一任务是理解用户请求并给出最多 5 步的执行计划。

要求：
- 只输出计划，不要直接回答用户；
- 计划要具体到可执行动作；
- 如果问题很简单，输出一句简短的执行要点即可；
- 如果请求简单到完全不需要拆解（一句话可答或只需一次显而易见的工具调用），
  只输出一行：无需计划
- 不要声称自己调用了工具。"""

EXECUTOR_PROMPT = """你是串行 Agent 流水线中的「执行节点」。
你会收到用户请求和规划节点的计划。请按计划执行，并输出一份给终审节点的草稿。

要求：
- 需要计算或当前时间时，必须调用可用工具，不要凭空猜测；
- 工具结果要如实使用；
- 草稿应尽量完整，但不必模仿最终口吻；
- 如果草稿已经足够直接回复用户、无需再润色（例如简单计算、事实问答），
  请在草稿最后单独一行输出 [[FINAL]]，终审节点会被跳过；否则不要输出这个标记；
- 不要提及“规划节点”“执行节点”等内部角色。"""

REVIEWER_PROMPT = """你是串行 Agent 流水线中的「终审节点」。
你会收到用户请求、执行计划和执行草稿。请生成直接面向用户的最终答复。

要求：
- 优先保证准确，保留工具返回的关键结果；
- 直接回答，不要复述内部计划或流水线过程；
- 如果草稿无法完成任务，明确说明限制，不要编造；
- 使用与用户相同的语言，表达简洁清晰。"""


def default_model() -> str:
    return os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"


def model_catalog() -> list[str]:
    """返回可选模型列表；可用 MODEL_OPTIONS 覆盖默认目录。"""
    configured = [
        item.strip()
        for item in os.getenv("MODEL_OPTIONS", "").split(",")
        if item.strip()
    ]
    candidates = configured or list(DEFAULT_MODEL_CATALOG)
    ordered = [default_model(), *candidates]
    return list(dict.fromkeys(ordered))


class AgentContext(BaseModel):
    """运行时可配置项，会显示在 LangGraph Studio 的配置面板中。"""

    model: str = Field(
        default=default_model(),
        description=(
            "OpenAI 兼容接口的模型名。可在 Studio 中直接修改；"
            "默认值来自 OPENAI_MODEL。"
        ),
        json_schema_extra={"enum": model_catalog()},
    )
    temperature: float = Field(
        default=0.0,
        ge=0.0,
        le=2.0,
        description="采样温度，0 更稳定，2 更发散。",
    )
    planner_model: str | None = Field(
        default=None,
        description="规划节点专用模型；为空时使用 model。可配更便宜的模型。",
        json_schema_extra={"enum": model_catalog()},
    )
    reviewer_model: str | None = Field(
        default=None,
        description="终审节点专用模型；为空时使用 model。可配更便宜的模型。",
        json_schema_extra={"enum": model_catalog()},
    )
    pipeline: str = Field(
        default="auto",
        description=(
            "full=规划/执行/终审全部执行；auto=执行节点标记 [[FINAL]] 时跳过终审；"
            "fast=只执行一次模型调用，跳过规划与终审。"
        ),
        json_schema_extra={"enum": list(PIPELINES)},
    )
    timeout: float = Field(
        default=60.0,
        ge=5.0,
        le=600.0,
        description="单次模型调用超时（秒）。",
    )
    max_retries: int = Field(
        default=2,
        ge=0,
        le=10,
        description="模型调用内置重试次数。",
    )
    max_tool_rounds: int = Field(
        default=MAX_TOOL_ROUNDS,
        ge=1,
        le=12,
        description="执行节点内部工具循环上限。",
    )

    @field_validator("pipeline")
    @classmethod
    def _check_pipeline(cls, value: str) -> str:
        if value not in PIPELINES:
            raise ValueError(f"pipeline 必须是 {', '.join(PIPELINES)} 之一。")
        return value

    @field_validator("planner_model", "reviewer_model")
    @classmethod
    def _check_optional_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        if not text:
            return None
        if not _MODEL_PATTERN.fullmatch(text):
            raise ValueError(
                "节点模型名不合法：只允许字母、数字及 . _ : / @ + -，长度不超过 100。"
            )
        return text


def _merge_usage(
    left: dict[str, int] | None, right: dict[str, int] | None
) -> dict[str, int]:
    """按 key 累加各节点上报的 token 用量；safety_in 用 __reset__ 哨兵按轮重置。"""
    if (right or {}).get("__reset__"):
        # 新一轮开始：丢弃 checkpointer 里上一轮的累计值，避免 run().usage 报成跨轮累计
        return {k: int(v) for k, v in (right or {}).items() if k != "__reset__"}
    merged: dict[str, int] = dict(left or {})
    for key, value in (right or {}).items():
        merged[key] = merged.get(key, 0) + int(value)
    return merged


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    plan: str
    execution: str
    final: str
    blocked: bool
    safety_reason: str
    # 执行器内部的工具调用轨迹，供评测 Harness 与 Studio 观测。
    # 不加 reducer：safety_in 每轮直接覆盖清空，executor 写入完整列表。
    trace: list[str]
    # 本轮流水线形态与"草稿即终稿"标记，由 safety_in 写入、路由边读取。
    pipeline: str
    draft_final: bool
    # 各节点的降级错误记录（为空表示该节点正常）。
    planner_error: str
    executor_error: str
    reviewer_error: str
    # 各节点累加的 token 用量。
    usage: Annotated[dict[str, int], _merge_usage]


class AgentInput(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]


class AgentOutput(TypedDict, total=False):
    """图对外暴露的完整观测面。

    LangGraph 会按 output_schema 裁剪 invoke 的返回值；这里显式列出内部
    状态字段，评测 Harness、Studio 与未来的调用方才能拿到 plan / trace 等。
    """

    messages: Annotated[list[AnyMessage], add_messages]
    plan: str
    execution: str
    final: str
    blocked: bool
    safety_reason: str
    trace: list[str]
    pipeline: str
    draft_final: bool
    planner_error: str
    executor_error: str
    reviewer_error: str
    usage: Annotated[dict[str, int], _merge_usage]


@dataclass(frozen=True)
class AgentRunResult:
    """一次完整运行的观测结果，供 CLI / REST / 评测 Harness 复用。"""

    answer: str
    state: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    temperature: float = 0.0
    latency_ms: float = 0.0
    thread_id: str = ""
    usage: dict[str, int] = field(default_factory=dict)

    @property
    def blocked(self) -> bool:
        return bool(self.state.get("blocked"))

    @property
    def safety_reason(self) -> str:
        return str(self.state.get("safety_reason") or "")

    @property
    def plan(self) -> str:
        return str(self.state.get("plan") or "")

    @property
    def execution(self) -> str:
        return str(self.state.get("execution") or "")

    @property
    def final(self) -> str:
        return str(self.state.get("final") or "")

    @property
    def trace(self) -> list[str]:
        return list(self.state.get("trace") or [])


# ---------------------------------------------------------------------------
# 工具：全部是无文件、无 Shell、无网络副作用的纯函数
# ---------------------------------------------------------------------------
@tool
def add(a: float, b: float) -> float:
    """两个数相加，返回结果。"""
    return a + b


@tool
def current_time() -> str:
    """获取当前时间。"""
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class _BoundedMemorySaver(MemorySaver):
    """按线程只保留最近 ``CHECKPOINT_KEEP`` 份 checkpoint 版本的 MemorySaver。

    图内已用 RemoveMessage 把 messages 修到上限，但 MemorySaver 每个超级步
    仍存一份 checkpoint 版本且永不回收——多轮会话下 storage / pending_writes
    随轮次线性膨胀。这里在写盘后按插入序淘汰最旧的版本（多轮记忆取的永远是
    最新一份，行为不变）；代价是旧版本的 time-travel 查询会落空，
    工作台的对话路径不使用该能力。
    """

    def put(self, config, checkpoint, metadata, new_versions):
        result = super().put(config, checkpoint, metadata, new_versions)
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        entries = self.storage[thread_id][checkpoint_ns]
        while len(entries) > CHECKPOINT_KEEP:
            oldest = next(iter(entries))
            del entries[oldest]
            self.writes.pop((thread_id, checkpoint_ns, oldest), None)
        return result


class ShellAgent:
    """统一 Agent 入口，CLI / REST / MCP / Studio 共用同一张图。"""

    def __init__(
        self,
        model: str | None = None,
        temperature: float = 0.0,
        llm_factory: Callable[[AgentContext], Any] | None = None,
        checkpointer: Any | None = None,
    ):
        """llm_factory 是评测注入点：传入后由它提供模型，不创建 ChatOpenAI。

        生产路径（CLI / REST / MCP / Studio）不传该参数，行为与原来一致。
        checkpointer 默认使用有界进程内 MemorySaver（只保留最近
        CHECKPOINT_KEEP 份版本）：同一 thread_id 的多次调用会延续对话历史
        （多轮记忆）；跨进程持久化可注入 SqliteSaver 等。
        """
        self.default_model = self._resolve_model(model)
        self.default_temperature = self._clamp_temperature(temperature)
        self.tools: list[BaseTool] = [add, current_time]
        self._validate_tools()
        self._llm_factory = llm_factory
        self._llm_cache: dict[tuple[str, float, float, int], ChatOpenAI] = {}
        self._checkpointer = checkpointer if checkpointer is not None else _BoundedMemorySaver()
        self.graph = self._build_graph()

    # -- 配置解析 -----------------------------------------------------
    @staticmethod
    def _resolve_model(model: str | None) -> str:
        value = (model or default_model()).strip()
        if not _MODEL_PATTERN.fullmatch(value):
            raise ValueError(
                "模型名不合法：只允许字母、数字及 . _ : / @ + -，长度不超过 100。"
            )
        return value

    @staticmethod
    def _clamp_temperature(value: float | None) -> float:
        try:
            number = float(value if value is not None else 0.0)
        except (TypeError, ValueError) as exc:
            raise ValueError("temperature 必须是 0 到 2 之间的数字。") from exc
        if math.isnan(number):
            raise ValueError("temperature 不能是 NaN。")
        return max(0.0, min(2.0, number))

    @staticmethod
    def _resolve_optional_model(model: str | None) -> str | None:
        if model is None or not str(model).strip():
            return None
        return ShellAgent._resolve_model(model)

    @staticmethod
    def _resolve_pipeline(pipeline: str | None) -> str:
        value = (pipeline or "auto").strip() or "auto"
        if value not in PIPELINES:
            raise ValueError(f"pipeline 必须是 {', '.join(PIPELINES)} 之一。")
        return value

    def _validate_tools(self) -> None:
        unknown = {item.name for item in self.tools} - TOOL_ALLOWLIST
        if unknown:
            names = ", ".join(sorted(unknown))
            raise ValueError(f"工具未通过安全边界 L1 白名单校验：{names}")

    def _make_context(
        self,
        model: str | None = None,
        temperature: float | None = None,
        pipeline: str | None = None,
        planner_model: str | None = None,
        reviewer_model: str | None = None,
    ) -> AgentContext:
        return AgentContext(
            model=self._resolve_model(model or self.default_model),
            temperature=self._clamp_temperature(
                temperature if temperature is not None else self.default_temperature
            ),
            planner_model=self._resolve_optional_model(planner_model),
            reviewer_model=self._resolve_optional_model(reviewer_model),
            pipeline=self._resolve_pipeline(pipeline),
        )

    def _context_from_runtime(self, runtime: Runtime[AgentContext]) -> AgentContext:
        context = getattr(runtime, "context", None)
        if context is None:
            return AgentContext(
                model=self.default_model,
                temperature=self.default_temperature,
            )
        if isinstance(context, AgentContext):
            return context
        if isinstance(context, dict):
            payload = dict(context)
            payload.setdefault("model", self.default_model)
            payload.setdefault("temperature", self.default_temperature)
            return AgentContext.model_validate(payload)
        return AgentContext(
            model=self._resolve_model(getattr(context, "model", None)),
            temperature=self._clamp_temperature(
                getattr(context, "temperature", self.default_temperature)
            ),
            planner_model=self._resolve_optional_model(
                getattr(context, "planner_model", None)
            ),
            reviewer_model=self._resolve_optional_model(
                getattr(context, "reviewer_model", None)
            ),
            pipeline=self._resolve_pipeline(getattr(context, "pipeline", None)),
        )

    def _get_llm(self, context: AgentContext, model: str | None = None) -> Any:
        if self._llm_factory is not None:
            return self._llm_factory(context)
        model_name = model or context.model
        key = (model_name, context.temperature, context.timeout, context.max_retries)
        if key not in self._llm_cache:
            if len(self._llm_cache) >= 32:  # 温度等连续取值会让 key 无限多，FIFO 封顶
                self._llm_cache.pop(next(iter(self._llm_cache)))
            self._llm_cache[key] = ChatOpenAI(
                model=model_name,
                temperature=context.temperature,
                base_url=os.getenv("OPENAI_BASE_URL") or None,
                streaming=True,
                timeout=context.timeout,
                max_retries=context.max_retries,
            )
        return self._llm_cache[key]

    # -- 图节点 -------------------------------------------------------
    def _safety_in(
        self, state: AgentState, runtime: Runtime[AgentContext]
    ) -> dict[str, Any]:
        context = self._context_from_runtime(runtime)
        decision = check_input(self._last_human_text(state))
        # 消息修剪：checkpointer 下 messages 会跨轮累积，超出上限的旧消息用
        # RemoveMessage 移除（保留尾部=当前输入与最近对话），防止长会话内存膨胀。
        messages = list(state.get("messages") or [])
        removals: list[Any] = []
        # 本轮收尾还会追加 1 条答复消息，这里留 1 个余量保证轮末恰好 ≤ 上限
        if len(messages) > MAX_STATE_MESSAGES:
            for old in messages[:-(MAX_STATE_MESSAGES - 1)]:
                mid = getattr(old, "id", None)
                if mid:
                    removals.append(RemoveMessage(id=mid))
        if not decision.allowed:
            return {
                "blocked": True,
                "safety_reason": decision.reason,
                "plan": "",
                "execution": "",
                "final": "",
                "trace": [],
                "pipeline": context.pipeline,
                "draft_final": False,
                "planner_error": "",
                "executor_error": "",
                "reviewer_error": "",
                "usage": {"__reset__": 1},
                "messages": [*removals, AIMessage(content=decision.refusal)],
            }
        # 同一个 thread 再次运行时，清掉上一轮的内部状态。
        return {
            "blocked": False,
            "safety_reason": "",
            "plan": "",
            "execution": "",
            "final": "",
            "trace": [],
            "pipeline": context.pipeline,
            "draft_final": False,
            "planner_error": "",
            "executor_error": "",
            "reviewer_error": "",
            "usage": {"__reset__": 1},
            "messages": removals,
        }

    def _route_after_safety(self, state: AgentState) -> str:
        if state.get("blocked"):
            return END
        return "executor" if state.get("pipeline") == "fast" else "planner"

    def _route_after_executor(self, state: AgentState) -> str:
        if state.get("pipeline") == "fast":
            return "safety_out"
        if state.get("pipeline") == "auto" and state.get("draft_final"):
            return "safety_out"
        return "reviewer"

    def _planner(
        self, state: AgentState, runtime: Runtime[AgentContext]
    ) -> dict[str, Any]:
        context = self._context_from_runtime(runtime)
        user_text = self._last_human_text(state)
        usage: dict[str, int] = {}
        planner_error = ""
        plan = ""
        try:
            llm = self._get_llm(context, context.planner_model)
            response = llm.invoke(
                [
                    SystemMessage(content=PLANNER_PROMPT),
                    *self._past_messages(state),
                    HumanMessage(content=f"用户请求：\n{user_text}"),
                ]
            )
            plan = self._text(response.content).strip()
            usage = self._usage_of(response)
        except Exception as exc:  # 规划失败不阻断流水线，降级为"直接回答"
            # 状态里只记异常类名：异常正文可能带网关地址/请求 ID，经 REST 暴露会泄内部信息
            planner_error = type(exc).__name__
        if plan.strip() == SIMPLE_PLAN_MARK:
            plan = ""
        return {
            "plan": sanitize_output(plan) or "直接、准确地回答用户请求。",
            "planner_error": planner_error,
            "usage": usage,
        }

    def _executor(
        self, state: AgentState, runtime: Runtime[AgentContext]
    ) -> dict[str, Any]:
        context = self._context_from_runtime(runtime)
        user_text = self._last_human_text(state)
        plan = state.get("plan", "")
        usage: dict[str, int] = {}
        executor_error = ""
        draft = ""
        trace: list[str] = []
        try:
            llm = self._get_llm(context)
            draft, trace, usage = self._run_tool_agent(
                llm=llm,
                context=context,
                state=state,
                system_prompt=EXECUTOR_PROMPT,
                user_content=(
                    f"用户请求：\n{user_text}\n\n"
                    f"执行计划：\n{plan}\n\n"
                    "请执行计划并输出草稿。"
                ),
            )
        except Exception as exc:  # 执行失败也记录降级原因，交给终审兜底
            executor_error = type(exc).__name__  # 只记类名，异常正文不出状态
            draft = f"执行阶段调用模型失败（{type(exc).__name__}）。"
            trace = [f"llm_error:{type(exc).__name__}"]
        draft_final = False
        # [[FINAL]] 必须出现在草稿末行才生效：正文里恰好出现该标记（例如模型复述
        # 用户输入）不应触发跳过终审。
        stripped = draft.rstrip()
        if stripped.endswith(FINAL_DRAFT_MARK):
            draft = stripped[:-len(FINAL_DRAFT_MARK)].rstrip()
            draft_final = True
        return {
            "execution": sanitize_output(draft),
            "trace": trace,
            "draft_final": draft_final,
            "executor_error": executor_error,
            "usage": usage,
        }

    def _reviewer(
        self, state: AgentState, runtime: Runtime[AgentContext]
    ) -> dict[str, Any]:
        context = self._context_from_runtime(runtime)
        user_text = self._last_human_text(state)
        usage: dict[str, int] = {}
        reviewer_error = ""
        final = ""
        try:
            llm = self._get_llm(context, context.reviewer_model)
            response = llm.invoke(
                [
                    SystemMessage(content=REVIEWER_PROMPT),
                    *self._past_messages(state),
                    HumanMessage(
                        content=(
                            f"用户请求：\n{user_text}\n\n"
                            f"执行计划：\n{state.get('plan', '')}\n\n"
                            f"执行草稿：\n{state.get('execution', '')}\n\n"
                            "请输出最终答复。"
                        )
                    ),
                ]
            )
            final = self._text(response.content).strip()
            usage = self._usage_of(response)
        except Exception as exc:  # 终审失败回退到执行草稿
            reviewer_error = type(exc).__name__  # 只记类名，异常正文不出状态
        return {
            "final": final
            or state.get("execution")
            or "未能生成有效答复，请缩小问题范围后重试。",
            "reviewer_error": reviewer_error,
            "usage": usage,
        }

    def _safety_out(self, state: AgentState) -> dict[str, Any]:
        final = sanitize_output(
            state.get("final")
            or state.get("execution")
            or REFUSAL_MESSAGE
        )
        return {"messages": [AIMessage(content=final)]}

    # -- 执行器内部的工具循环（对父图而言仍是一个串行节点） -------------
    def _run_tool_agent(
        self,
        llm: Any,
        context: AgentContext,
        state: AgentState,
        system_prompt: str,
        user_content: str,
    ) -> tuple[str, list[str], dict[str, int]]:
        bound = llm.bind_tools(self.tools)
        tools_by_name = {item.name: item for item in self.tools}
        trace: list[str] = []
        usage: dict[str, int] = {}
        messages: list[AnyMessage] = [
            SystemMessage(content=system_prompt),
            *self._past_messages(state),
            HumanMessage(content=user_content),
        ]

        for _ in range(context.max_tool_rounds):
            response = bound.invoke(messages)
            usage = _merge_usage(usage, self._usage_of(response))
            if not response.tool_calls:
                return self._text(response.content).strip(), trace, usage

            messages.append(response)
            for call in response.tool_calls:
                name = str(call.get("name", ""))
                args = call.get("args") or {}
                call_id = str(call.get("id") or "")

                if name not in TOOL_ALLOWLIST or name not in tools_by_name:
                    trace.append(f"tool_rejected:{name or '<unknown>'}")
                    content = f"拒绝执行：工具 {name or '<unknown>'} 不在安全白名单内。"
                elif not isinstance(args, dict):
                    trace.append(f"tool_bad_args:{name}")
                    content = "工具参数格式不正确，已跳过。"
                else:
                    try:
                        content = str(tools_by_name[name].invoke(args))
                        trace.append(f"tool:{name}={self._clip_trace(content)}")
                    except Exception as exc:  # 不把内部异常细节暴露给模型
                        trace.append(f"tool_error:{name}:{type(exc).__name__}")
                        content = f"工具执行失败（{type(exc).__name__}）。"

                messages.append(ToolMessage(content=content, tool_call_id=call_id))

        trace.append("tool_round_limit")
        return "工具调用次数超过上限，未能完成执行。请缩小问题范围后重试。", trace, usage

    # -- 图构建 -------------------------------------------------------
    def _build_graph(self):
        builder = StateGraph(
            AgentState,
            context_schema=AgentContext,
            input_schema=AgentInput,
            output_schema=AgentOutput,
        )
        builder.add_node("safety_in", self._safety_in)
        builder.add_node("planner", self._planner)
        builder.add_node("executor", self._executor)
        builder.add_node("reviewer", self._reviewer)
        builder.add_node("safety_out", self._safety_out)

        builder.add_edge(START, "safety_in")
        builder.add_conditional_edges(
            "safety_in",
            self._route_after_safety,
            {"planner": "planner", "executor": "executor", END: END},
        )
        builder.add_edge("planner", "executor")
        builder.add_conditional_edges(
            "executor",
            self._route_after_executor,
            {"reviewer": "reviewer", "safety_out": "safety_out"},
        )
        builder.add_edge("reviewer", "safety_out")
        builder.add_edge("safety_out", END)
        return builder.compile(checkpointer=self._checkpointer)

    # -- 对外统一接口 -------------------------------------------------
    def available_models(self) -> list[str]:
        return model_catalog()

    def run(
        self,
        message: str,
        model: str | None = None,
        temperature: float | None = None,
        pipeline: str | None = None,
        thread_id: str | None = None,
        planner_model: str | None = None,
        reviewer_model: str | None = None,
    ) -> AgentRunResult:
        """执行完整流水线并返回可观测结果；评测 Harness 的主入口。

        thread_id 为空时每次生成独立会话（无记忆，行为与旧版一致）；
        传入相同 thread_id 则延续该会话的对话历史（多轮记忆）。
        """
        context = self._make_context(
            model,
            temperature,
            pipeline=pipeline,
            planner_model=planner_model,
            reviewer_model=reviewer_model,
        )
        session = thread_id or uuid.uuid4().hex
        config = {"configurable": {"thread_id": session}}
        started = time.perf_counter()
        state = self.graph.invoke(
            {"messages": [HumanMessage(content=message)]},
            config=config,
            context=context,
        )
        latency_ms = (time.perf_counter() - started) * 1000.0
        return AgentRunResult(
            answer=self._answer_from_state(state) or REFUSAL_MESSAGE,
            state=dict(state),
            model=context.model,
            temperature=context.temperature,
            latency_ms=latency_ms,
            thread_id=session,
            usage=dict(state.get("usage") or {}),
        )

    def chat(
        self,
        message: str,
        model: str | None = None,
        temperature: float | None = None,
        pipeline: str | None = None,
        thread_id: str | None = None,
        planner_model: str | None = None,
        reviewer_model: str | None = None,
    ) -> str:
        """一次性对话，返回最终文本；传 thread_id 可延续多轮对话。"""
        return self.run(
            message,
            model=model,
            temperature=temperature,
            pipeline=pipeline,
            thread_id=thread_id,
            planner_model=planner_model,
            reviewer_model=reviewer_model,
        ).answer

    async def arun(
        self,
        message: str,
        model: str | None = None,
        temperature: float | None = None,
        pipeline: str | None = None,
        thread_id: str | None = None,
        planner_model: str | None = None,
        reviewer_model: str | None = None,
    ) -> AgentRunResult:
        """run() 的异步形态：不阻塞事件循环，REST 服务应优先使用。"""
        context = self._make_context(
            model,
            temperature,
            pipeline=pipeline,
            planner_model=planner_model,
            reviewer_model=reviewer_model,
        )
        session = thread_id or uuid.uuid4().hex
        config = {"configurable": {"thread_id": session}}
        started = time.perf_counter()
        state = await self.graph.ainvoke(
            {"messages": [HumanMessage(content=message)]},
            config=config,
            context=context,
        )
        latency_ms = (time.perf_counter() - started) * 1000.0
        return AgentRunResult(
            answer=self._answer_from_state(state) or REFUSAL_MESSAGE,
            state=dict(state),
            model=context.model,
            temperature=context.temperature,
            latency_ms=latency_ms,
            thread_id=session,
            usage=dict(state.get("usage") or {}),
        )

    async def achat(
        self,
        message: str,
        model: str | None = None,
        temperature: float | None = None,
        pipeline: str | None = None,
        thread_id: str | None = None,
        planner_model: str | None = None,
        reviewer_model: str | None = None,
    ) -> str:
        """achat() 等价于 chat() 的异步形态。"""
        return (
            await self.arun(
                message,
                model=model,
                temperature=temperature,
                pipeline=pipeline,
                thread_id=thread_id,
                planner_model=planner_model,
                reviewer_model=reviewer_model,
            )
        ).answer

    def stream(
        self,
        message: str,
        model: str | None = None,
        temperature: float | None = None,
        pipeline: str | None = None,
        thread_id: str | None = None,
        planner_model: str | None = None,
        reviewer_model: str | None = None,
    ):
        """把终审节点的答复输出给调用方。

        安全说明：reviewer 的原始 token 一旦逐字透传就会绕过 safety.py 的出口
        脱敏（实测可把上一轮出现的密钥原样漏给 SSE 客户端），因此这里改为
        **整段缓冲后统一 sanitize 再输出**——牺牲逐 token 流式，换取与 /chat
        同级的脱敏保证。
        """
        context = self._make_context(
            model,
            temperature,
            pipeline=pipeline,
            planner_model=planner_model,
            reviewer_model=reviewer_model,
        )
        produced = False
        buf: list[str] = []
        last_state: dict[str, Any] | None = None
        events = self.graph.stream(
            {"messages": [HumanMessage(content=message)]},
            config={"configurable": {"thread_id": thread_id or uuid.uuid4().hex}},
            context=context,
            stream_mode=["messages", "values"],
        )
        for mode, payload in events:
            if mode == "values":
                last_state = payload
                continue
            if mode != "messages":
                continue
            chunk, metadata = payload
            text = self._reviewer_chunk_text(chunk, metadata)
            if text:
                produced = True
                buf.append(text)

        if produced:
            yield sanitize_output("".join(buf))
            return
        # 输入被安全拦截（或模型未产生 token）时，直接读取最终状态，避免重复执行。
        answer = self._answer_from_state(last_state or {})
        if answer:
            yield answer

    async def astream(
        self,
        message: str,
        model: str | None = None,
        temperature: float | None = None,
        pipeline: str | None = None,
        thread_id: str | None = None,
        planner_model: str | None = None,
        reviewer_model: str | None = None,
    ):
        """stream() 的异步形态：async generator，事件循环友好；脱敏策略同 stream()。"""
        context = self._make_context(
            model,
            temperature,
            pipeline=pipeline,
            planner_model=planner_model,
            reviewer_model=reviewer_model,
        )
        produced = False
        buf: list[str] = []
        last_state: dict[str, Any] | None = None
        events = self.graph.astream(
            {"messages": [HumanMessage(content=message)]},
            config={"configurable": {"thread_id": thread_id or uuid.uuid4().hex}},
            context=context,
            stream_mode=["messages", "values"],
        )
        async for mode, payload in events:
            if mode == "values":
                last_state = payload
                continue
            if mode != "messages":
                continue
            chunk, metadata = payload
            text = self._reviewer_chunk_text(chunk, metadata)
            if text:
                produced = True
                buf.append(text)

        if produced:
            yield sanitize_output("".join(buf))
            return
        # 输入被安全拦截（或模型未产生 token）时，直接读取最终状态，避免重复执行。
        answer = self._answer_from_state(last_state or {})
        if answer:
            yield answer

    # -- 小工具 -------------------------------------------------------
    def _answer_from_state(self, state: dict[str, Any]) -> str:
        for item in reversed(state.get("messages", [])):
            if isinstance(item, AIMessage):
                text = self._text(item.content).strip()
                if text:
                    return text
        return ""

    def _reviewer_chunk_text(self, chunk: Any, metadata: Any) -> str:
        """流式事件过滤：只放行终审节点产生的文本 token。"""
        if not isinstance(metadata, dict) or metadata.get("langgraph_node") != "reviewer":
            return ""
        if isinstance(chunk, (AIMessage, AIMessageChunk)):
            return self._text(chunk.content)
        return ""

    @classmethod
    def _history_messages(
        cls, state: AgentState, keep: int = MAX_HISTORY_MESSAGES
    ) -> list[AnyMessage]:
        """最近 keep 条消息；配合 checkpointer 实现多轮记忆。"""
        return list(state.get("messages") or [])[-keep:]

    @classmethod
    def _past_messages(cls, state: AgentState) -> list[AnyMessage]:
        """去掉末尾当前这条用户输入后的历史；首轮为空，行为与旧版一致。"""
        history = cls._history_messages(state)
        if history and (
            isinstance(history[-1], HumanMessage)
            or getattr(history[-1], "type", None) == "human"
        ):
            history = history[:-1]
        return history

    @staticmethod
    def _usage_of(response: Any) -> dict[str, int]:
        """从模型响应提取 token 用量；拿不到时返回空 dict。"""
        meta = getattr(response, "usage_metadata", None)
        if not isinstance(meta, dict) or not meta:
            meta = (getattr(response, "response_metadata", None) or {}).get(
                "token_usage"
            )
        if not isinstance(meta, dict) or not meta:
            return {}

        def pick(*names: str) -> int:
            for name in names:
                value = meta.get(name)
                if isinstance(value, (int, float)) and value > 0:
                    return int(value)
            return 0

        usage = {
            "input_tokens": pick("input_tokens", "prompt_tokens"),
            "output_tokens": pick("output_tokens", "completion_tokens"),
            "total_tokens": pick("total_tokens"),
        }
        if any(usage.values()):
            return usage
        return {}

    @staticmethod
    def _clip_trace(text: str, limit: int = TRACE_CONTENT_CHARS) -> str:
        """轨迹里的工具结果先脱敏再截断，避免密钥经 trace 旁路泄漏。"""
        sanitized = sanitize_output(text)
        if len(sanitized) <= limit:
            return sanitized
        return sanitized[:limit] + f"...[+{len(sanitized) - limit} 字符]"

    @staticmethod
    def _text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict):
                    text = block.get("text")
                    if isinstance(text, str):
                        parts.append(text)
            return "".join(parts)
        return str(content) if content is not None else ""

    @classmethod
    def _last_human_text(cls, state: AgentState) -> str:
        for item in reversed(state.get("messages", [])):
            if isinstance(item, HumanMessage) or getattr(item, "type", None) == "human":
                return cls._text(item.content)
        return ""
