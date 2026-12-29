"""上下文加载与静态 FAQ 缓存探测节点（0 LLM 调用加速通道）。"""

from typing import Any

from starlette.concurrency import run_in_threadpool

from app.agents.domain_rules import detect_intent_by_keywords, extract_order_no
from app.agents.nodes.intent_node import resolve_number_selection
from app.agents.state import CustomerServiceState, empty_usage, safe_emit_event
from app.config.constants import INTENT_CONSULT, INTENT_OTHER
from app.infrastructure.logging.logger import logger
from app.infrastructure.redis.faq_cache import get_cached_faq
from app.infrastructure.redis.memory_store import get_recent_history
from app.infrastructure.redis.pending_store import get_pending_session


def _load_context_sync(
    user_id: int,
    session_id: str,
    safe_message: str,
    order_no_param: str,
) -> dict[str, Any]:
    pending = get_pending_session(user_id)
    history = get_recent_history(user_id, session_id, limit=10, fallback_to_db=True)

    # 静态 FAQ 缓存安全探测条件：
    # 无挂起槽位 + 非数字菜单 + 参数与文本均无订单号 + 未命中退换货/投诉交易关键词
    faq_hit = None
    if (
        pending is None
        and not order_no_param
        and resolve_number_selection(safe_message) is None
        and not extract_order_no(safe_message)
        and detect_intent_by_keywords(safe_message) == INTENT_OTHER
    ):
        faq_hit = get_cached_faq(safe_message, intent=INTENT_CONSULT)

    return {"pending": pending, "history": history, "faq_hit": faq_hit}


async def context_node(state: CustomerServiceState) -> dict[str, Any]:
    """注入挂起槽位、最近多轮历史，并在安全边界内探测静态 FAQ 缓存。"""
    safe_emit_event(
        "THINKING",
        {"step": "context_node", "text": "正在加载会话上下文并检查知识缓存..."},
    )
    loaded = await run_in_threadpool(
        _load_context_sync,
        state["user_id"],
        state["session_id"],
        state["safe_message"],
        state["order_no_param"],
    )

    faq_hit = loaded["faq_hit"]
    if faq_hit is not None:
        logger.info(
            "静态 FAQ 缓存命中 | uid=%s | sim=%.2f | kb_ver=%s",
            state["user_id"],
            faq_hit.get("similarity", 1.0),
            faq_hit.get("kb_version", 1),
        )
        safe_emit_event(
            "THINKING",
            {
                "step": "context_node",
                "text": (
                    f"命中静态 FAQ 缓存（相似度 {faq_hit.get('similarity', 1.0):.2f}，"
                    "0 LLM 调用直接返回）"
                ),
            },
        )
        return {
            "pending_session": loaded["pending"],
            "chat_history": loaded["history"],
            "intent": INTENT_CONSULT,
            "cache_hit": True,
            "cache_similarity": float(faq_hit.get("similarity", 1.0)),
            "reply_text": str(faq_hit["answer"]),
            "sources": list(faq_hit.get("sources") or []),
            "usage": empty_usage(),
            "clear_pending": False,
        }

    return {
        "pending_session": loaded["pending"],
        "chat_history": loaded["history"],
        "cache_hit": False,
    }
