"""统一客服主 LangGraph StateGraph 编排层。

流转拓扑：
  safety_in -> context -> [cache_hit -> persist | pending -> slot_merge | new -> intent]
  slot_merge -> [missing -> clarify | complete -> business_router]
  intent -> business_router -> {refund, exchange, complaint, consult, clarify}
  {refund, exchange, complaint, consult, clarify} -> safety_out -> persist -> END
"""

import threading
from typing import Any, Optional

from starlette.concurrency import run_in_threadpool

from app.agents.domain_rules import (
    extract_order_no,
    intent_to_cn,
    is_quality_issue,
)
from app.agents.nodes import intent_node
from app.agents.nodes.clarify_node import execute_clarify
from app.agents.nodes.consult_node import astream_consult
from app.agents.nodes.context_node import context_node
from app.agents.nodes.exchange_node import execute_exchange
from app.agents.nodes.persist_node import persist_node
from app.agents.nodes.refund_node import execute_refund
from app.agents.nodes.safety_node import safety_in_node, safety_out_node
from app.agents.nodes.slot_merge_node import slot_merge_node
from app.agents.nodes.types import NodeResult
from app.agents.state import CustomerServiceState, merge_usage, safe_emit_event
from app.agents.subgraphs.complaint_graph import execute_complaint
from app.config.constants import (
    INTENT_COMPLAINT,
    INTENT_CONSULT,
    INTENT_EXCHANGE,
    INTENT_OTHER,
    INTENT_REFUND,
    QUALITY_IMAGE_HINT,
)
from app.infrastructure.database.session import session_scope
from app.infrastructure.llm.usage_tracker import UsageTracker
from app.infrastructure.logging.logger import logger
from app.repositories import aftersale_repo, order_repo

_graph_lock = threading.Lock()
_compiled_main_graph: Optional[Any] = None


def _route_after_context(state: CustomerServiceState) -> str:
    if state.get("cache_hit"):
        return "persist"
    if state.get("pending_session"):
        return "slot_merge"
    return "intent"


def _route_after_slot_merge(state: CustomerServiceState) -> str:
    if state.get("reply_text") or state.get("missing_fields"):
        return "clarify"
    return _route_by_intent(state)


async def _intent_router_node(state: CustomerServiceState) -> dict[str, Any]:
    safe_message = state["safe_message"]
    order_no = state["order_no_param"] or extract_order_no(safe_message)

    selected = intent_node.resolve_number_selection(safe_message)
    if selected is not None:
        safe_emit_event(
            "THINKING",
            {"step": "intent_node", "text": f"已选择服务菜单：{intent_to_cn(selected)}"},
        )
        return {
            "intent": selected,
            "resolved_order_no": order_no,
            "resolved_reason": safe_message,
        }

    tracker = UsageTracker()
    intent = await run_in_threadpool(
        intent_node.detect_intent_by_llm, safe_message, usage_tracker=tracker
    )
    safe_emit_event(
        "THINKING",
        {"step": "intent_node", "text": f"意图识别完成：{intent_to_cn(intent)} ({intent})"},
    )
    return {
        "intent": intent,
        "resolved_order_no": order_no,
        "resolved_reason": safe_message,
        "usage": merge_usage(state.get("usage"), tracker.to_dict()),
    }


def _route_by_intent(state: CustomerServiceState) -> str:
    intent = state.get("intent") or INTENT_OTHER
    if intent == INTENT_REFUND:
        return "refund"
    if intent == INTENT_EXCHANGE:
        return "exchange"
    if intent == INTENT_COMPLAINT:
        return "complaint"
    if intent == INTENT_CONSULT:
        if intent_node.resolve_number_selection(state.get("safe_message")) == INTENT_CONSULT:
            return "clarify"
        return "consult"
    return "clarify"


def _map_node_result(
    result: NodeResult,
    *,
    intent: str,
    order_no: str,
    reason: str,
) -> dict[str, Any]:
    update: dict[str, Any] = {
        "reply_text": result.reply_text,
        "need_image": result.need_image,
        "sources": result.sources,
        "action_payload": result.action_payload,
    }
    if result.need_fields:
        update["next_pending"] = {
            "intent": intent,
            "order_no": order_no or None,
            "reason": reason or None,
            "missing_fields": list(result.need_fields),
            "stage": result.next_stage or f"awaiting_{'_'.join(result.need_fields)}",
        }
        update["clear_pending"] = False
    else:
        update["next_pending"] = None
        update["clear_pending"] = result.clear_pending
    return update


def _check_quality_intercept(
    user_id: int,
    order_no: str,
    reason_text: str,
    intent: str,
) -> Optional[dict[str, Any]]:
    """质量问题退换货在传图前拦截：不落库，返回 REQUEST_IMAGE 引导前端传图。"""
    if not order_no or not is_quality_issue(reason_text):
        return None
    with session_scope() as db:
        order = order_repo.get_order_by_no(db, user_id=user_id, order_no=order_no)
        if order is None:
            return None
        active = aftersale_repo.find_active_aftersale(db, user_id=user_id, order_id=order.id)
        if active is not None:
            return None

    action_cn = "退款" if intent == INTENT_REFUND else "换货"
    reply = (
        f"检测到您反馈的是商品质量问题。如需发起{action_cn}申请，"
        "请上传一张能看清问题的商品照片：系统将调用多模态模型比对"
        f"「您的描述」与「图片内容」是否一致，{action_cn}申请会随核验结果一起"
        f"提交管理员人工审批。在您提交照片之前，系统不会生成{action_cn}申请。"
    )
    return {
        "reply_text": reply,
        "need_image": True,
        "clear_pending": True,
        "next_pending": None,
        "action_payload": {
            "type": "REQUEST_IMAGE",
            "intent": intent,
            "order_no": order_no,
            "complaint_content": reason_text,
        },
    }


async def _aftersale_rule_node(state: CustomerServiceState, intent: str) -> dict[str, Any]:
    order_no = state.get("resolved_order_no") or ""
    reason_text = state.get("resolved_reason") or state["safe_message"]
    action_cn = "退款" if intent == INTENT_REFUND else "换货"

    if state.get("intercept_quality_image", True):
        intercepted = await run_in_threadpool(
            _check_quality_intercept,
            state["user_id"],
            order_no,
            reason_text,
            intent,
        )
        if intercepted is not None:
            safe_emit_event(
                "THINKING",
                {"step": f"{intent}_node", "text": f"命中质量问题关键词，引导传图核验后再提交{action_cn}单"},
            )
            return intercepted

    safe_emit_event(
        "THINKING",
        {"step": f"{intent}_node", "text": f"正在校验订单与 7 天{action_cn}规则..."},
    )
    fn = execute_refund if intent == INTENT_REFUND else execute_exchange
    res = await run_in_threadpool(fn, state["user_id"], order_no, reason_text)
    return _map_node_result(res, intent=intent, order_no=order_no, reason=reason_text)


async def _refund_node(state: CustomerServiceState) -> dict[str, Any]:
    return await _aftersale_rule_node(state, INTENT_REFUND)


async def _exchange_node(state: CustomerServiceState) -> dict[str, Any]:
    return await _aftersale_rule_node(state, INTENT_EXCHANGE)


async def _complaint_node(state: CustomerServiceState) -> dict[str, Any]:
    order_no = state.get("resolved_order_no") or ""
    reason_text = state.get("resolved_reason") or state["safe_message"]
    safe_emit_event("THINKING", {"step": "complaint_node", "text": "正在运行投诉受理子图..."})

    res = await run_in_threadpool(execute_complaint, state["user_id"], order_no, reason_text)
    if is_quality_issue(reason_text) and not res.need_fields and "已受理" in res.reply_text:
        res.reply_text = f"{res.reply_text}\n\n{QUALITY_IMAGE_HINT}"
        res.need_image = True
        res.action_payload = {
            "type": "REQUEST_IMAGE",
            "intent": INTENT_COMPLAINT,
            "order_no": order_no,
            "complaint_content": reason_text,
        }

    mapped = _map_node_result(res, intent=INTENT_COMPLAINT, order_no=order_no, reason=reason_text)
    mapped["usage"] = merge_usage(state.get("usage"), res.usage)
    return mapped


async def _consult_node(state: CustomerServiceState) -> dict[str, Any]:
    safe_emit_event("THINKING", {"step": "consult_node", "text": "正在检索知识库并生成回答..."})
    res, streamed = await astream_consult(
        state["safe_message"],
        chat_history=state.get("chat_history"),
        emit_chunk=lambda delta, srcs: safe_emit_event(
            "ANSWER_CHUNK",
            {"delta": delta, "sources": srcs},
        ),
    )
    return {
        "reply_text": res.reply_text,
        "sources": res.sources,
        "streamed": streamed,
        "clear_pending": False,
        "usage": merge_usage(state.get("usage"), res.usage),
    }


def _clarify_node(state: CustomerServiceState) -> dict[str, Any]:
    if state.get("reply_text"):
        return {}
    if intent_node.resolve_number_selection(state.get("safe_message")) == INTENT_CONSULT:
        return {
            "reply_text": "好的，您选择了产品咨询，请直接描述您想了解的产品安装、使用或售后规则问题。",
            "clear_pending": False,
        }
    return {"reply_text": execute_clarify(state["safe_message"]).reply_text, "clear_pending": False}


def get_main_graph() -> Any:
    """惰性编译并缓存客服主 StateGraph。"""
    global _compiled_main_graph
    if _compiled_main_graph is not None:
        return _compiled_main_graph

    with _graph_lock:
        if _compiled_main_graph is not None:
            return _compiled_main_graph
        from langgraph.graph import END, StateGraph

        graph = StateGraph(CustomerServiceState)
        graph.add_node("safety_in", safety_in_node)
        graph.add_node("context", context_node)
        graph.add_node("slot_merge", slot_merge_node)
        graph.add_node("intent", _intent_router_node)
        graph.add_node("refund", _refund_node)
        graph.add_node("exchange", _exchange_node)
        graph.add_node("complaint", _complaint_node)
        graph.add_node("consult", _consult_node)
        graph.add_node("clarify", _clarify_node)
        graph.add_node("safety_out", safety_out_node)
        graph.add_node("persist", persist_node)

        graph.set_entry_point("safety_in")
        graph.add_edge("safety_in", "context")
        graph.add_conditional_edges(
            "context",
            _route_after_context,
            {"persist": "persist", "slot_merge": "slot_merge", "intent": "intent"},
        )
        graph.add_conditional_edges(
            "slot_merge",
            _route_after_slot_merge,
            {
                "clarify": "clarify",
                "refund": "refund",
                "exchange": "exchange",
                "complaint": "complaint",
                "consult": "consult",
            },
        )
        graph.add_conditional_edges(
            "intent",
            _route_by_intent,
            {
                "refund": "refund",
                "exchange": "exchange",
                "complaint": "complaint",
                "consult": "consult",
                "clarify": "clarify",
            },
        )
        for node_name in ("refund", "exchange", "complaint", "consult", "clarify"):
            graph.add_edge(node_name, "safety_out")
        graph.add_edge("safety_out", "persist")
        graph.add_edge("persist", END)

        _compiled_main_graph = graph.compile()
        logger.info("客服主 LangGraph StateGraph 编译完成")
    return _compiled_main_graph
