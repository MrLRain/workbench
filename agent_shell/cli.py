"""形态 1：CLI 入口。

用法：
    python -m agent_shell.cli ask "帮我算 1+2"
    python -m agent_shell.cli ask "帮我算 1+2" --model gpt-4o --verbose
    python -m agent_shell.cli chat                  # 交互模式，同会话多轮记忆
    python -m agent_shell.cli chat --pipeline fast  # 只跑执行节点，最快最省
    python -m agent_shell.cli eval --tag safety
"""

from __future__ import annotations

import uuid

import typer

from agent_shell.core import PIPELINES, AgentRunResult, ShellAgent, model_catalog

app = typer.Typer()

PIPELINE_OPTION = typer.Option(
    None,
    "--pipeline",
    "-p",
    help="full / auto / fast；fast 只跑执行节点（单次模型调用）",
)


def _check_pipeline(pipeline: str | None) -> None:
    """CLI 入口先校验，避免非法值在图内部炸出长 traceback。"""
    if pipeline is not None and pipeline not in PIPELINES:
        raise typer.BadParameter(f"pipeline 只能是 {' / '.join(PIPELINES)}")


def _print_verbose(result: AgentRunResult) -> None:
    typer.echo("--- verbose ---")
    if result.plan:
        typer.echo(f"计划: {result.plan}")
    if result.trace:
        typer.echo(f"轨迹: {', '.join(result.trace)}")
    if result.usage:
        typer.echo(f"token: {result.usage.get('total_tokens', 0)}"
                   f" (输入 {result.usage.get('input_tokens', 0)}"
                   f" / 输出 {result.usage.get('output_tokens', 0)})")
    for key in ("planner_error", "executor_error", "reviewer_error"):
        if result.state.get(key):
            typer.echo(f"降级[{key}]: {result.state[key]}")
    typer.echo(f"thread: {result.thread_id} | 耗时 {result.latency_ms:.0f}ms")


@app.command()
def ask(
    message: str,
    model: str | None = typer.Option(
        None, "--model", "-m", help="模型名；默认读取 OPENAI_MODEL"
    ),
    temperature: float | None = typer.Option(
        None, "--temperature", "-t", min=0.0, max=2.0, help="采样温度"
    ),
    pipeline: str | None = PIPELINE_OPTION,
    verbose: bool = typer.Option(False, "--verbose", "-v", help="输出计划/轨迹/用量"),
):
    """单次提问。"""
    _check_pipeline(pipeline)
    agent = ShellAgent()
    result = agent.run(message, model=model, temperature=temperature, pipeline=pipeline)
    typer.echo(result.answer)
    if verbose:
        _print_verbose(result)


@app.command()
def chat(
    model: str | None = typer.Option(
        None, "--model", "-m", help="模型名；默认读取 OPENAI_MODEL"
    ),
    temperature: float | None = typer.Option(
        None, "--temperature", "-t", min=0.0, max=2.0, help="采样温度"
    ),
    pipeline: str | None = PIPELINE_OPTION,
    verbose: bool = typer.Option(False, "--verbose", "-v", help="每轮输出计划/轨迹/用量"),
):
    """进入交互式对话；同一会话自动延续上下文（多轮记忆）。"""
    _check_pipeline(pipeline)
    agent = ShellAgent()
    session = uuid.uuid4().hex
    active_model = model or agent.default_model
    typer.echo(f"ShellAgent 交互模式（模型：{active_model}，输入 exit 退出）")
    typer.echo(f"可选模型：{', '.join(model_catalog())}")
    while True:
        msg = typer.prompt("你")
        if msg.strip().lower() in {"exit", "quit"}:
            break
        result = agent.run(
            msg,
            model=model,
            temperature=temperature,
            pipeline=pipeline,
            thread_id=session,
        )
        typer.echo(f"agent: {result.answer}")
        if verbose:
            _print_verbose(result)


@app.command("eval")
def eval_cmd(
    cases: str = typer.Option(None, "--cases", "-c", help="用例文件路径"),
    mode: str = typer.Option("offline", "--mode", help="offline（默认）/ live"),
    case: str | None = typer.Option(None, "--case", help="只跑指定 id，逗号分隔"),
    tag: str | None = typer.Option(None, "--tag", help="只跑指定标签，逗号分隔"),
    model: str | None = typer.Option(None, "--model", "-m", help="覆盖模型名"),
    temperature: float | None = typer.Option(
        None, "--temperature", min=0.0, max=2.0, help="覆盖采样温度"
    ),
    out: str = typer.Option(None, "--out", "-o", help="JSON 报告路径"),
    no_report: bool = typer.Option(False, "--no-report", help="不写 JSON 报告"),
    list_cases: bool = typer.Option(False, "--list", help="只列出用例，不执行"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="只输出摘要"),
    judge: bool = typer.Option(False, "--judge", help="live 模式用 LLM 裁判语义正确性"),
):
    """跑评测 Harness；退出码 0 表示全部通过，可直接接 CI。"""
    from agent_shell.harness import DEFAULT_CASES, DEFAULT_REPORT, main as harness_main

    argv: list[str] = ["--mode", mode]
    argv += ["--cases", str(cases or DEFAULT_CASES)]
    argv += ["--out", str(out or DEFAULT_REPORT)]
    if case:
        argv += ["--case", case]
    if tag:
        argv += ["--tag", tag]
    if model:
        argv += ["--model", model]
    if temperature is not None:
        argv += ["--temperature", str(temperature)]
    if no_report:
        argv.append("--no-report")
    if list_cases:
        argv.append("--list")
    if quiet:
        argv.append("--quiet")
    if judge:
        argv.append("--judge")
    raise typer.Exit(code=harness_main(argv))


if __name__ == "__main__":
    app()
