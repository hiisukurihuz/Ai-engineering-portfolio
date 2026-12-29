"""多轮挂起会话槽位合并节点（从 StateGraph 中独立拆分，保持图编排文件精简）。"""

from typing import Any

from app.agents.domain_rules import build_missing_prompt, extract_order_no, intent_to_cn
from app.agents.state import CustomerServiceState, safe_emit_event
from app.config.constants import INTENT_REFUND


def slot_merge_node(state: CustomerServiceState) -> dict[str, Any]:
    """合并已有挂起会话与本轮用户输入，校验仍缺失的订单号/原因槽位。"""
    session = state["pending_session"] or {}
    session_intent = session.get("intent") or INTENT_REFUND
    missing = list(session.get("missing_fields") or [])
    new_order_no = state["order_no_param"] or session.get("order_no") or ""
    new_reason = session.get("reason") or ""
    safe_message = state["safe_message"]

    if "order_no" in missing:
        extracted = extract_order_no(safe_message)
        if extracted:
            new_order_no = extracted
            missing = [f for f in missing if f != "order_no"]
        else:
            cn_name = intent_to_cn(session_intent)
            return {
                "intent": session_intent,
                "resolved_order_no": new_order_no,
                "resolved_reason": new_reason,
                "missing_fields": missing,
                "reply_text": f"请您提供订单号（例如 ORD202609050004），以便我为您办理{cn_name}。",
                "next_pending": {
                    "intent": session_intent,
                    "order_no": new_order_no or None,
                    "reason": new_reason or None,
                    "missing_fields": missing,
                    "stage": "awaiting_order_no",
                },
                "clear_pending": False,
            }

    if "reason" in missing:
        new_reason = f"{new_reason} {safe_message}".strip() if new_reason else safe_message
        missing = [f for f in missing if f != "reason"]

    if missing:
        return {
            "intent": session_intent,
            "resolved_order_no": new_order_no,
            "resolved_reason": new_reason,
            "missing_fields": missing,
            "reply_text": build_missing_prompt(missing, session_intent),
            "next_pending": {
                "intent": session_intent,
                "order_no": new_order_no or None,
                "reason": new_reason or None,
                "missing_fields": missing,
                "stage": f"awaiting_{'_'.join(missing)}",
            },
            "clear_pending": False,
        }

    safe_emit_event(
        "THINKING",
        {"step": "slot_merge", "text": f"已补全{intent_to_cn(session_intent)}所需信息，开始规则核验..."},
    )
    return {
        "intent": session_intent,
        "resolved_order_no": new_order_no,
        "resolved_reason": new_reason or safe_message,
        "missing_fields": [],
    }
