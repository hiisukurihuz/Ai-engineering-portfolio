"""对话编排与标准 SSE 流式服务层。"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any, Optional
from uuid import uuid4

from app.agents.graph import get_main_graph
from app.agents.state import (
    CustomerServiceState,
    build_initial_state,
    reset_stream_emitter,
    set_stream_emitter,
)
from app.infrastructure.logging.context import (
    get_request_id,
    reset_request_context,
    set_request_context,
)
from app.infrastructure.logging.logger import logger
from app.models.user_models import UserInfor
from app.schemas.chat_schema import ChatSyncResponse, UsageSchema

_STREAM_DONE = object()


def format_sse(event: str, data: dict[str, Any]) -> str:
    """按统一契约封装单条 SSE 帧：data: {"event": ..., "data": ...}\n\n。"""
    payload = json.dumps({"event": event, "data": data}, ensure_ascii=False)
    return f"data: {payload}\n\n"


def _resolve_session_id(session_id: Optional[str]) -> str:
    cleaned = (session_id or "").strip()
    return cleaned or f"sess_{uuid4().hex[:16]}"


def _build_finished_payload(state: CustomerServiceState) -> dict[str, Any]:
    return {
        "session_id": state["session_id"],
        "message_id": state.get("assistant_message_id"),
        "display_message": state.get("safe_message") or state["raw_message"],
        "reply": state.get("reply_text") or "",
        "intent": state.get("intent") or "",
        "need_image": bool(state.get("need_image", False)),
        "sources": list(state.get("sources") or []),
        "action": state.get("action_payload"),
        "usage": dict(state.get("usage") or {}),
        "latency_ms": int(state.get("latency_ms") or 0),
        "cached": bool(state.get("cache_hit", False)),
        "request_id": state["request_id"],
    }


async def stream_chat_events(
    user: UserInfor,
    *,
    order_no: str = "",
    message: str,
    session_id: Optional[str] = None,
) -> AsyncIterator[str]:
    """驱动主 StateGraph 并实时推送 SSE 事件（THINKING -> ACTION -> ANSWER_CHUNK -> USAGE -> FINISHED）。"""
    resolved_session = _resolve_session_id(session_id)
    req_id = get_request_id()
    ctx_tokens = set_request_context(session_id=resolved_session, user_id=str(user.id))

    initial_state = build_initial_state(
        request_id=req_id,
        user_id=int(user.id),
        username=user.username,
        session_id=resolved_session,
        raw_message=message,
        order_no_param=order_no,
        started_at=time.perf_counter(),
    )

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[Any] = asyncio.Queue()

    def _emit_to_queue(item: dict[str, Any]) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, item)

    emitter_token = set_stream_emitter(_emit_to_queue)
    graph_task: Optional[asyncio.Task[Any]] = None

    try:
        graph = get_main_graph()
        graph_task = asyncio.create_task(graph.ainvoke(initial_state))
        graph_task.add_done_callback(
            lambda _: loop.call_soon_threadsafe(queue.put_nowait, _STREAM_DONE)
        )

        while True:
            item = await queue.get()
            if item is _STREAM_DONE:
                break
            if isinstance(item, dict):
                ev = str(item.get("event") or "THINKING")
                ev_data = item.get("data") or {}
                yield format_sse(ev, ev_data)

        final_state: CustomerServiceState = await graph_task

        action_payload = final_state.get("action_payload")
        if action_payload:
            yield format_sse("ACTION", action_payload)

        if not final_state.get("streamed"):
            yield format_sse(
                "ANSWER_CHUNK",
                {
                    "delta": final_state.get("reply_text") or "",
                    "sources": list(final_state.get("sources") or []),
                },
            )

        usage_data = {
            **dict(final_state.get("usage") or {}),
            "cached": bool(final_state.get("cache_hit", False)),
        }
        yield format_sse("USAGE", usage_data)
        yield format_sse("FINISHED", _build_finished_payload(final_state))
    except Exception as exc:
        logger.exception("SSE 对话流异常 | sess=%s | err=%s", resolved_session, type(exc).__name__)
        yield format_sse(
            "ERROR",
            {
                "code": "CHAT_ERROR",
                "message": "服务繁忙，请稍后重试",
                "request_id": req_id,
            },
        )
    finally:
        if graph_task is not None and not graph_task.done():
            graph_task.cancel()
            try:
                await graph_task
            except BaseException:
                pass
        reset_stream_emitter(emitter_token)
        reset_request_context(ctx_tokens)


async def invoke_chat_sync(
    user: UserInfor,
    *,
    order_no: str = "",
    message: str,
    session_id: Optional[str] = None,
) -> ChatSyncResponse:
    """非流式兼容入口：复用主 StateGraph 执行并返回完整响应契约。"""
    resolved_session = _resolve_session_id(session_id)
    req_id = get_request_id()
    tokens = set_request_context(session_id=resolved_session, user_id=str(user.id))

    initial_state = build_initial_state(
        request_id=req_id,
        user_id=int(user.id),
        username=user.username,
        session_id=resolved_session,
        raw_message=message,
        order_no_param=order_no,
        started_at=time.perf_counter(),
    )

    try:
        graph = get_main_graph()
        final_state: CustomerServiceState = await graph.ainvoke(initial_state)
        return ChatSyncResponse(
            reply=final_state.get("reply_text") or "",
            display_message=final_state.get("safe_message") or message,
            need_image=bool(final_state.get("need_image", False)),
            intent=final_state.get("intent") or "",
            session_id=resolved_session,
            message_id=final_state.get("assistant_message_id"),
            sources=list(final_state.get("sources") or []),
            action=final_state.get("action_payload"),
            usage=UsageSchema(**(final_state.get("usage") or {})),
            latency_ms=int(final_state.get("latency_ms") or 0),
            cached=bool(final_state.get("cache_hit", False)),
            request_id=req_id,
        )
    finally:
        reset_request_context(tokens)
