"""退款与换货节点共享的前置规则校验辅助函数（消除重复逻辑）。"""

from typing import Optional

from sqlalchemy.orm import Session

from app.agents.domain_rules import days_since_sign
from app.agents.nodes.types import NodeResult
from app.infrastructure.logging.logger import logger
from app.infrastructure.redis.guards import acquire_idempotency_lock
from app.models.order_aftersale_models import OrderInfor
from app.repositories import aftersale_repo, order_repo


def validate_aftersale_preconditions(
    db: Session,
    *,
    user_id: int,
    order_no: str,
    intent_key: str,
    action_label: str,
) -> tuple[Optional[OrderInfor], Optional[int], Optional[NodeResult], bool]:
    """执行退换货公共前置校验，返回 (order, sign_days, short_circuit_result, lock_acquired)。"""
    if not order_no:
        return (
            None,
            None,
            NodeResult(
                reply_text=f"办理{action_label}需要绑定订单号，请提供您的订单号（例如 ORD202609050004）。",
                need_fields=["order_no"],
                clear_pending=False,
                next_stage="awaiting_order_no",
            ),
            False,
        )

    order = order_repo.get_order_by_no(db, user_id=user_id, order_no=order_no)
    if order is None:
        return (
            None,
            None,
            NodeResult(
                reply_text=f"未查询到订单号「{order_no}」，无法办理{action_label}，请核对订单号。"
            ),
            False,
        )

    recent = aftersale_repo.find_recent_aftersale(
        db,
        user_id=user_id,
        order_id=order.id,
        aftersale_type=action_label,
    )
    if recent is not None:
        logger.info("命中数据库幂等窗口 | order=%s | no=%s", order_no, recent.aftersale_no)
        return (
            None,
            None,
            NodeResult(
                reply_text=(
                    f"您的订单「{order_no}」已有正在处理的{action_label}申请"
                    f"（售后单号：{recent.aftersale_no}，状态：{recent.status}），"
                    "无需重复提交，请耐心等待处理。"
                )
            ),
            False,
        )

    active = aftersale_repo.find_active_aftersale(db, user_id=user_id, order_id=order.id)
    if active is not None:
        logger.info("命中一单一售后拦截 | order=%s | no=%s", order_no, active.aftersale_no)
        return (
            None,
            None,
            NodeResult(
                reply_text=(
                    f"您的订单「{order_no}」已有售后申请"
                    f"（售后单号：{active.aftersale_no}，类型：{active.type}，状态：{active.status}），"
                    "一个订单仅支持一次退款或换货，无需重复提交，请耐心等待处理。"
                )
            ),
            False,
        )

    sign_days = days_since_sign(order)
    if sign_days is None:
        status = (order.status or "").strip()
        if status == "待支付":
            return (
                None,
                None,
                NodeResult(reply_text=f"订单「{order_no}」尚未支付，暂不支持申请{action_label}。"),
                False,
            )
        if status == "已取消":
            return (
                None,
                None,
                NodeResult(reply_text=f"订单「{order_no}」已取消，无需申请{action_label}。"),
                False,
            )
        return (
            None,
            None,
            NodeResult(
                reply_text=f"订单「{order_no}」尚未签收，暂不支持申请{action_label}，请在签收后再申请。"
            ),
            False,
        )

    if not acquire_idempotency_lock(user_id, order_no, intent_key):
        logger.info("命中 Redis 分布式防重锁 | uid=%s | order=%s", user_id, order_no)
        return (
            None,
            None,
            NodeResult(
                reply_text=f"您的订单「{order_no}」正在受理{action_label}中，请勿短期内重复提交。"
            ),
            False,
        )

    return order, sign_days, None, True
