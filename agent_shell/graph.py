"""LangGraph Studio / LangGraph CLI 的图导出入口。

`langgraph.json` 指向本文件的 `graph` 变量。Studio 会读取
`AgentContext` 中的 model / temperature 作为运行时配置。
"""

from __future__ import annotations

from agent_shell.core import ShellAgent

graph = ShellAgent().graph

__all__ = ["graph"]
