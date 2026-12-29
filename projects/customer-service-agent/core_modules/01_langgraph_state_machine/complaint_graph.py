"""投诉处理 LangGraph 子图（订单校验 -> 投诉分类 -> SAVEPOINT 事务落库）。"""

import threading
from typing import Any, Optional, TypedDict

from sqlalchemy.orm import Session

from app.agents.domain_rules import detect_complaint_type_by_keywords
from app.agents.nodes.types import NodeResult
from app.config.constants import COMPLAINT_TYPES, INTENT_COMPLAINT
from app.infrastructure.database.session import session_scope
from app.infrastructure.llm.factory import invoke_llm_text
from app.infrastructure.llm.prompt_loader import load_prompt
from app.infrastructure.llm.usage_tracker import UsageTracker
from app.infrastructure.logging.logger import logger
from app.infrastructure.redis.guards import (
    acquire_idempotency_lock,
    release_idempotency_lock,
)
from app.repositories import aftersale_repo, order_repo


class ComplaintState(TypedDict):
    """投诉处理子图状态定义。"""

    user_id: int
    order_no: str
    message: str
    order: Optional[Any]
    complaint_type: str
    aftersale_no: str
    reply: str
    usage: dict[str, int]


def detect_complaint_type_by_llm(
    message: Optional[str],
    *,
    usage_tracker: Optional[UsageTracker] = None,
) -> str:
    """优先调用 LLM 识别投诉类型，失败或输出异常时回退关键词匹配。"""
    cleaned = (message or "").strip()
    if not cleaned:
        return "其他"

    try:
        system_prompt = load_prompt("complaint_type_v1")
        raw = invoke_llm_text(
            system_prompt,
            f"用户投诉内容：{cleaned}\n投诉类型：",
            usage_tracker=usage_tracker,
        )
    except Exception as exc:
        logger.warning("LLM 投诉分类异常，回退关键词匹配 | err=%s", type(exc).__name__)
        return detect_complaint_type_by_keywords(cleaned)

    if not raw:
        return detect_complaint_type_by_keywords(cleaned)

    for ctype in COMPLAINT_TYPES:
        if ctype in raw:
            return ctype
    if "其他" in raw:
        return "其他"
    return detect_complaint_type_by_keywords(cleaned)


def _node_validate_order(state: ComplaintState) -> dict[str, Any]:
    with session_scope() as db:
        order = order_repo.get_order_by_no(
            db, user_id=state["user_id"], order_no=state["order_no"]
        )
        if order is not None:
            db.expunge(order)
    logger.debug("投诉子图校验订单 | order=%s | found=%s", state["order_no"], order is not None)
    return {"order": order}


def _node_detect_type(state: ComplaintState) -> dict[str, Any]:
    tracker = UsageTracker()
    ctype = detect_complaint_type_by_llm(state["message"], usage_tracker=tracker)
    logger.debug("投诉子图分类完成 | type=%s", ctype)
    return {"complaint_type": ctype, "usage": tracker.to_dict()}


def _node_create_records(state: ComplaintState) -> dict[str, Any]:
    order = state["order"]
    assert order is not None
    with session_scope() as db:
        aftersale = aftersale_repo.create_complaint_aftersale(
            db,
            user_id=state["user_id"],
            order=order,
            content=state["message"],
            complaint_type=state["complaint_type"],
        )
    logger.info("投诉子图落库完成 | no=%s", aftersale.aftersale_no)
    return {"aftersale_no": aftersale.aftersale_no}


def _node_build_reply(state: ComplaintState) -> dict[str, Any]:
    reply = (
        f"您的投诉已受理（投诉单号：{state['aftersale_no']}），"
        f"投诉类型：{state['complaint_type']}。将转人工客服跟进处理，"
        "本助手不再继续处理该事项，请您耐心等待。"
    )
    return {"reply": reply}


def _node_reject(state: ComplaintState) -> dict[str, Any]:
    return {"reply": f"未查询到订单号「{state['order_no']}」，投诉不予受理，请核对订单号。"}


def _route_after_order(state: ComplaintState) -> str:
    return "reject" if state.get("order") is None else "detect_type"


_graph_lock = threading.Lock()
_compiled_complaint_graph: Optional[Any] = None


def get_complaint_graph() -> Optional[Any]:
    """懒加载并缓存编译后的投诉 LangGraph 子图。"""
    global _compiled_complaint_graph
    if _compiled_complaint_graph is not None:
        return _compiled_complaint_graph

    with _graph_lock:
        if _compiled_complaint_graph is not None:
            return _compiled_complaint_graph
        try:
            from langgraph.graph import END, StateGraph
        except ImportError:
            return None

        graph = StateGraph(ComplaintState)
        graph.add_node("validate_order", _node_validate_order)
        graph.add_node("detect_type", _node_detect_type)
        graph.add_node("create_records", _node_create_records)
        graph.add_node("build_reply", _node_build_reply)
        graph.add_node("reject", _node_reject)

        graph.set_entry_point("validate_order")
        graph.add_conditional_edges(
            "validate_order",
            _route_after_order,
            {"reject": "reject", "detect_type": "detect_type"},
        )
        graph.add_edge("detect_type", "create_records")
        graph.add_edge("create_records", "build_reply")
        graph.add_edge("build_reply", END)
        graph.add_edge("reject", END)

        _compiled_complaint_graph = graph.compile()
        logger.info("投诉处理 LangGraph 子图编译完成")
    return _compiled_complaint_graph


def run_complaint_flow(user_id: int, order_no: str, message: str) -> tuple[str, dict[str, int]]:
    """执行投诉 LangGraph 子图（未安装 langgraph 时自动走等价兜底）。"""
    graph = get_complaint_graph()
    if graph is not None:
        initial_state: ComplaintState = {
            "user_id": user_id,
            "order_no": order_no,
            "message": message,
            "order": None,
            "complaint_type": "",
            "aftersale_no": "",
            "reply": "",
            "usage": {},
        }
        final_state = graph.invoke(initial_state)
        return (
            final_state.get("reply") or "投诉处理异常，请稍后再试。",
            final_state.get("usage") or {},
        )

    with session_scope() as db:
        order = order_repo.get_order_by_no(db, user_id=user_id, order_no=order_no)
        if order is None:
            return f"未查询到订单号「{order_no}」，投诉不予受理，请核对订单号。", {}
        tracker = UsageTracker()
        ctype = detect_complaint_type_by_llm(message, usage_tracker=tracker)
        aftersale = aftersale_repo.create_complaint_aftersale(
            db, user_id=user_id, order=order, content=message, complaint_type=ctype
        )
        return (
            f"您的投诉已受理（投诉单号：{aftersale.aftersale_no}），"
            f"投诉类型：{ctype}。将转人工客服跟进处理，"
            "本助手不再继续处理该事项，请您耐心等待。",
            tracker.to_dict(),
        )


def execute_complaint(
    user_id: int,
    order_no: str,
    message: str,
    *,
    db: Optional[Session] = None,
) -> NodeResult:
    """执行投诉前置校验、幂等防重与投诉子图落库。"""
    if not order_no:
        return NodeResult(
            reply_text="办理投诉需要绑定订单号，请提供您的订单号（例如 ORD202609050004）。",
            need_fields=["order_no"],
            clear_pending=False,
            next_stage="awaiting_order_no",
        )

    def _check_order_and_recent(session: Session) -> Optional[NodeResult]:
        order = order_repo.get_order_by_no(session, user_id=user_id, order_no=order_no)
        if order is None:
            return NodeResult(reply_text=f"未查询到订单号「{order_no}」，投诉不予受理，请核对订单号。")
        recent = aftersale_repo.find_recent_aftersale(
            session, user_id=user_id, order_id=order.id, aftersale_type="投诉"
        )
        if recent is not None:
            return NodeResult(
                reply_text=(
                    f"您的订单「{order_no}」已有正在处理的投诉"
                    f"（投诉单号：{recent.aftersale_no}，状态：{recent.status}），"
                    "无需重复提交，请耐心等待处理。"
                )
            )
        return None

    if db is not None:
        short_circuit = _check_order_and_recent(db)
    else:
        with session_scope() as session:
            short_circuit = _check_order_and_recent(session)
    if short_circuit is not None:
        return short_circuit

    if not acquire_idempotency_lock(user_id, order_no, INTENT_COMPLAINT):
        return NodeResult(reply_text=f"您的订单「{order_no}」投诉正在受理中，请勿重复提交。")

    try:
        reply, usage = run_complaint_flow(user_id, order_no, message)
        return NodeResult(reply_text=reply, usage=usage)
    except Exception:
        release_idempotency_lock(user_id, order_no, INTENT_COMPLAINT)
        raise
