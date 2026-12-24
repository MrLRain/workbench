"""形态 2：REST API 入口（FastAPI）。

用法：
    uvicorn agent_shell.server:app --reload
接口：
    GET  /models                      -> 可选模型列表
    POST /chat   {"message": "...", "model": "..."} -> {"reply": "..."}
    POST /stream {"message": "...", "model": "..."} -> SSE 流式
可选字段（/chat 与 /stream 通用）：
    session_id  传相同值可延续多轮对话（服务进程内记忆）；缺省为一次性会话
    pipeline    full / auto / fast，缺省 auto
    planner_model / reviewer_model  为规划 / 终审节点指定独立（更便宜的）模型
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agent_shell.core import ShellAgent

logger = logging.getLogger(__name__)

app = FastAPI(title="ShellAgent", description="LangChain + LangGraph 串行 Agent")
_agent = ShellAgent()


class ChatRequest(BaseModel):
    message: str = Field(description="用户输入")
    model: str | None = Field(
        default=None,
        description="模型名；为空时使用 OPENAI_MODEL 或服务默认值",
    )
    temperature: float | None = Field(
        default=None, ge=0.0, le=2.0, description="采样温度"
    )
    session_id: str | None = Field(
        default=None,
        max_length=128,
        description="会话 ID；传相同值延续多轮对话，缺省为一次性会话",
    )
    pipeline: str | None = Field(
        default=None,
        description="full / auto / fast；缺省 auto（执行节点可跳过终审）",
    )
    planner_model: str | None = Field(
        default=None, description="规划节点专用模型；为空时使用 model"
    )
    reviewer_model: str | None = Field(
        default=None, description="终审节点专用模型；为空时使用 model"
    )


@app.get("/models")
def models():
    return {
        "default": _agent.default_model,
        "models": _agent.available_models(),
    }


@app.post("/chat")
async def chat(req: ChatRequest):
    try:
        run = await _agent.arun(
            req.message,
            model=req.model,
            temperature=req.temperature,
            pipeline=req.pipeline,
            thread_id=req.session_id,
            planner_model=req.planner_model,
            reviewer_model=req.reviewer_model,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Agent chat failed")
        raise HTTPException(
            status_code=500, detail="Agent 执行失败，请查看服务端日志。"
        ) from exc
    return {
        "reply": run.answer,
        "session_id": run.thread_id,
        "usage": run.usage,
        "blocked": run.blocked,
        "node_errors": {
            key: run.state.get(key)
            for key in ("planner_error", "executor_error", "reviewer_error")
            if run.state.get(key)
        },
    }


@app.post("/stream")
async def stream(req: ChatRequest):
    async def gen():
        try:
            async for text in _agent.astream(
                req.message,
                model=req.model,
                temperature=req.temperature,
                pipeline=req.pipeline,
                thread_id=req.session_id,
                planner_model=req.planner_model,
                reviewer_model=req.reviewer_model,
            ):
                # SSE 的 data 不能包含裸换行，按行拆成多个事件。
                normalized = text.replace("\r\n", "\n").replace("\r", "\n")
                for line in normalized.split("\n"):
                    yield f"data: {line}\n\n"
        except ValueError as exc:
            yield f"data: [参数错误] {exc}\n\n"
        except Exception:
            logger.exception("Agent stream failed")
            yield "data: [服务错误] Agent 执行失败，请查看服务端日志。\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/health")
def health():
    return {"status": "ok"}
