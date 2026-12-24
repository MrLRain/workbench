"""形态 3：MCP Server 入口（fastmcp）。

把 ShellAgent 暴露成一个 MCP 工具，供其它 agent / MCP 客户端调用。

用法：
    python -m agent_shell.mcp_server
"""

from __future__ import annotations

from fastmcp import FastMCP

from agent_shell.core import ShellAgent

mcp = FastMCP("ShellAgent")

_agent = ShellAgent()


@mcp.tool()
def ask_agent(
    question: str,
    model: str | None = None,
    session: str | None = None,
    pipeline: str | None = None,
) -> str:
    """向 ShellAgent 提问，返回回答。

    model 为空时使用默认模型；session 传相同值可延续多轮对话；
    pipeline 可选 full / auto / fast（fast 只执行一次模型调用）。
    """
    return _agent.chat(
        question,
        model=model,
        thread_id=(session or "").strip()[:128] or None,  # 会话 ID 限长，防滥用
        pipeline=pipeline,
    )


if __name__ == "__main__":
    mcp.run()
