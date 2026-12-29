"""LangGraph 主状态机状态定义与 ContextVar 实时流式事件桥接。"""

from contextvars import ContextVar, Token
from typing import Any, Callable, Literal, Optional, TypedDict

IntentType = Literal["refund", "exchange", "complaint", "consult", "other"]

StreamEmitter = Callable[[dict[str, Any]], None]
_stream_emitter_var: ContextVar[Optional[StreamEmitter]] = ContextVar(
    "stream_emitter", default=None
)


class CustomerServiceState(TypedDict):
    """电商多模态客服主 StateGraph 全局状态契约。"""

    # 输入上下文
    request_id: str
    user_id: int
    username: str
    session_id: str
    raw_message: str
    safe_message: str
    order_no_param: str
    intercept_quality_image: bool

    # 会话与短期记忆（context_node 注入）
    pending_session: Optional[dict[str, Any]]
    chat_history: list[dict[str, str]]

    # 路由决策与槽位
    intent: Optional[str]
    resolved_order_no: str
    resolved_reason: str
    missing_fields: list[str]
    cache_hit: bool
    cache_similarity: float

    # 业务执行结果
    reply_text: str
    need_image: bool
    next_pending: Optional[dict[str, Any]]
    clear_pending: bool
    sources: list[dict[str, Any]]
    action_payload: Optional[dict[str, Any]]
    streamed: bool
    assistant_message_id: Optional[int]

    # 观测统计
    usage: dict[str, int]
    latency_ms: int
    started_at: float


def empty_usage() -> dict[str, int]:
    """返回全零 Token 统计结构。"""
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cache_read_tokens": 0,
        "llm_calls": 0,
    }


def merge_usage(base: Optional[dict[str, int]], delta: Optional[dict[str, int]]) -> dict[str, int]:
    """合并两段用量字典并返回新字典（无副作用）。"""
    out = empty_usage()
    for src in (base or {}, delta or {}):
        for key in out:
            out[key] += int(src.get(key, 0) or 0)
    return out


def build_initial_state(
    *,
    request_id: str,
    user_id: int,
    username: str,
    session_id: str,
    raw_message: str,
    order_no_param: str = "",
    started_at: float = 0.0,
    intercept_quality_image: bool = True,
) -> CustomerServiceState:
    """构造主状态机初始状态字典。"""
    return CustomerServiceState(
        request_id=request_id,
        user_id=user_id,
        username=username,
        session_id=session_id,
        raw_message=raw_message,
        safe_message="",
        order_no_param=(order_no_param or "").strip(),
        intercept_quality_image=intercept_quality_image,
        pending_session=None,
        chat_history=[],
        intent=None,
        resolved_order_no="",
        resolved_reason="",
        missing_fields=[],
        cache_hit=False,
        cache_similarity=0.0,
        reply_text="",
        need_image=False,
        next_pending=None,
        clear_pending=False,
        sources=[],
        action_payload=None,
        streamed=False,
        assistant_message_id=None,
        usage=empty_usage(),
        latency_ms=0,
        started_at=started_at,
    )


def set_stream_emitter(emitter: Optional[StreamEmitter]) -> Token[Optional[StreamEmitter]]:
    """绑定当前协程流的实时事件发射器。"""
    return _stream_emitter_var.set(emitter)


def reset_stream_emitter(token: Token[Optional[StreamEmitter]]) -> None:
    """恢复流式发射器上下文。"""
    _stream_emitter_var.reset(token)


def safe_emit_event(event: str, data: dict[str, Any]) -> None:
    """向当前 SSE 流安全投递实时事件（非流式调用下静默跳过）。"""
    emitter = _stream_emitter_var.get()
    if callable(emitter):
        try:
            emitter({"event": event, "data": data})
        except Exception:
            pass
