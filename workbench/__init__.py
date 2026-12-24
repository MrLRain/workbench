"""Workbench —— 基于 OpenHarness 的 Agent 任务工作台。

与 ``agent_shell``（LangGraph 串行 DAG 脚手架）并列，是另一条主干：
- 用 OpenHarness 的工具 / 权限 / 运行时约定组织能力；
- 数据库持久化任务、会话、审计与代码向量；
- 聊天指令驱动任务处理，提供 Web 页面、导出与打印排版。

所有能力默认离线可跑（本地向量化 + 规则意图解析），不产生 API 费用。
"""

from __future__ import annotations

__version__ = "0.2.14"
