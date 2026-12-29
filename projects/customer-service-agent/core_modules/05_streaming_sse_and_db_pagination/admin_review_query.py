"""管理端「统一审核工作台」数据库侧 UNION ALL 分页查询。

彻底替代 v1.0 全表加载入内存后再切片的做法：
  1. SQL 层构建 AftersaleRecord（左连按 aftersale_id 聚合的最新 QualityCheck）
     与独立 QualityCheck（aftersale_id IS NULL）的 UNION ALL 子查询；
  2. 在 SQL 层执行 WHERE 筛选、COUNT(*) 统计以及 ORDER BY sort_time DESC LIMIT/OFFSET；
  3. 仅按当前页命中的 record_id / quality_id 批量回查详情对象，杜绝 N+1 与内存膨胀。
"""

from typing import Any, Optional

from sqlalchemy import and_, case, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from app.models.order_aftersale_models import AftersaleRecord, AftersaleReview, OrderInfor
from app.models.quality_models import QualityCheck
from app.models.user_models import UserInfor
from app.schemas.common import calc_total_pages, fmt_dt

TERMINAL_AFTERSALE_STATUSES = frozenset({"已通过", "已驳回", "已完成", "已到账"})


def _build_unified_subquery():
    qc_by_as = (
        select(
            QualityCheck.aftersale_id.label("aftersale_id"),
            func.max(QualityCheck.id).label("quality_id"),
        )
        .where(QualityCheck.aftersale_id.isnot(None))
        .group_by(QualityCheck.aftersale_id)
        .subquery("qc_by_as")
    )

    branch_aftersale = (
        select(
            literal("aftersale").label("kind"),
            AftersaleRecord.id.label("record_id"),
            qc_by_as.c.quality_id.label("quality_id"),
            AftersaleRecord.created_at.label("sort_time"),
            AftersaleRecord.type.label("filter_type"),
            AftersaleRecord.status.label("as_status"),
            func.coalesce(QualityCheck.review_status, "").label("q_review_status"),
            case((qc_by_as.c.quality_id.isnot(None), 1), else_=0).label("has_quality"),
            case(
                (and_(QualityCheck.id.isnot(None), QualityCheck.image_path != ""), 1),
                else_=0,
            ).label("has_img"),
            case(
                (
                    or_(
                        QualityCheck.review_status == "待审批",
                        ~AftersaleRecord.status.in_(tuple(TERMINAL_AFTERSALE_STATUSES)),
                    ),
                    1,
                ),
                else_=0,
            ).label("is_pending"),
        )
        .select_from(AftersaleRecord)
        .outerjoin(qc_by_as, qc_by_as.c.aftersale_id == AftersaleRecord.id)
        .outerjoin(QualityCheck, QualityCheck.id == qc_by_as.c.quality_id)
    )

    branch_quality = select(
        literal("quality").label("kind"),
        QualityCheck.id.label("record_id"),
        QualityCheck.id.label("quality_id"),
        QualityCheck.created_at.label("sort_time"),
        literal("质量核验").label("filter_type"),
        literal("").label("as_status"),
        QualityCheck.review_status.label("q_review_status"),
        literal(1).label("has_quality"),
        case((QualityCheck.image_path != "", 1), else_=0).label("has_img"),
        case((QualityCheck.review_status == "待审批", 1), else_=0).label("is_pending"),
    ).where(QualityCheck.aftersale_id.is_(None))

    return union_all(branch_aftersale, branch_quality).subquery("unified_reviews")


def _assemble_review_item(
    a: Optional[AftersaleRecord],
    q: Optional[QualityCheck],
    orders: dict[int, OrderInfor],
    users: dict[int, UserInfor],
    latest_review: dict[int, AftersaleReview],
) -> dict[str, Any]:
    order_id = a.order_id if a is not None else (q.order_id if q is not None else None)
    order = orders.get(order_id) if order_id else None
    uid = a.user_id if a is not None else q.user_id
    user = users.get(uid)
    review = latest_review.get(a.id) if a is not None else None
    created = a.created_at if a is not None else q.created_at

    review_result = review.result if review else ""
    review_remark = review.remark if review else ""
    reviewed_at = fmt_dt(review.created_at) if review else ""
    if review is None and q is not None:
        review_result = {"已通过": "通过", "已拒绝": "拒绝"}.get(q.review_status, "")
        review_remark = q.review_remark or ""
        reviewed_at = fmt_dt(q.reviewed_at)

    target = ""
    if q is not None and q.review_status == "待审批":
        target = "quality"
    elif a is not None and a.status not in TERMINAL_AFTERSALE_STATUSES:
        target = "aftersale"

    if a is not None and q is not None:
        source = "售后+质量核验"
    elif q is not None:
        source = "质量核验"
    else:
        source = "售后申请"

    return {
        "key": f"a{a.id}" if a is not None else f"q{q.id}",
        "aftersale_id": a.id if a is not None else None,
        "quality_id": q.id if q is not None else None,
        "aftersale_no": a.aftersale_no if a is not None else "",
        "check_no": q.check_no if q is not None else "",
        "source": source,
        "type": a.type if a is not None else "质量核验",
        "order_no": order.order_no if order else (q.order_no if q else ""),
        "product_name": order.product_name if order else "",
        "amount": str(order.amount) if order else "",
        "username": user.username if user else "",
        "content": a.content if a is not None else (q.complaint_content if q else ""),
        "status": a.status if a is not None else (q.review_status if q else ""),
        "quality_review_status": q.review_status if q else "",
        "quality_consistency": q.consistency if q else "",
        "quality_vision_desc": q.vision_desc if q else "",
        "quality_match_reason": q.match_reason if q else "",
        "quality_vision_ok": bool(q.vision_ok) if q else False,
        "has_image": bool(q and q.image_path),
        "created_at": fmt_dt(created),
        "updated_at": fmt_dt(a.updated_at if a is not None else q.updated_at),
        "review_result": review_result,
        "review_remark": review_remark,
        "reviewed_at": reviewed_at,
        "review_target": target,
        "can_review": bool(target),
    }


def list_unified_reviews_paginated(
    db: Session,
    *,
    status: str = "",
    record_type: str = "",
    review_state: str = "",
    has_image: Optional[bool] = None,
    page: int = 1,
    page_size: int = 10,
) -> tuple[list[dict[str, Any]], int, int, int]:
    """数据库侧 UNION ALL 统一审核分页查询（零全表加载）。"""
    unified = _build_unified_subquery()
    conds = []

    if status == "待处理" or review_state == "pending":
        conds.append(unified.c.is_pending == 1)
    elif review_state == "reviewed":
        conds.append(unified.c.is_pending == 0)

    if status and status != "待处理":
        conds.append(
            or_(unified.c.as_status == status, unified.c.q_review_status == status)
        )

    if record_type == "质量核验":
        conds.append(unified.c.has_quality == 1)
    elif record_type:
        conds.append(unified.c.filter_type == record_type)

    if has_image is True:
        conds.append(unified.c.has_img == 1)
    elif has_image is False:
        conds.append(unified.c.has_img == 0)

    total_stmt = select(func.count()).select_from(unified)
    if conds:
        total_stmt = total_stmt.where(*conds)
    total = int(db.execute(total_stmt).scalar() or 0)
    total_pages = calc_total_pages(total, page_size)
    safe_page = min(max(1, page), total_pages)

    page_stmt = select(unified.c.kind, unified.c.record_id, unified.c.quality_id)
    if conds:
        page_stmt = page_stmt.where(*conds)
    page_stmt = (
        page_stmt.order_by(unified.c.sort_time.desc(), unified.c.record_id.desc())
        .offset((safe_page - 1) * page_size)
        .limit(page_size)
    )
    page_refs = db.execute(page_stmt).all()
    if not page_refs:
        return [], total, safe_page, total_pages

    as_ids = [int(r.record_id) for r in page_refs if r.kind == "aftersale"]
    q_ids = [int(r.quality_id) for r in page_refs if r.quality_id is not None]

    aftersales = (
        {a.id: a for a in db.query(AftersaleRecord).filter(AftersaleRecord.id.in_(as_ids)).all()}
        if as_ids
        else {}
    )
    qualities = (
        {q.id: q for q in db.query(QualityCheck).filter(QualityCheck.id.in_(q_ids)).all()}
        if q_ids
        else {}
    )

    order_ids = {a.order_id for a in aftersales.values() if a.order_id}
    order_ids |= {q.order_id for q in qualities.values() if q.order_id}
    user_ids = {a.user_id for a in aftersales.values()} | {q.user_id for q in qualities.values()}

    orders = (
        {o.id: o for o in db.query(OrderInfor).filter(OrderInfor.id.in_(order_ids)).all()}
        if order_ids
        else {}
    )
    users = (
        {u.id: u for u in db.query(UserInfor).filter(UserInfor.id.in_(user_ids)).all()}
        if user_ids
        else {}
    )

    latest_review: dict[int, AftersaleReview] = {}
    if as_ids:
        for rv in (
            db.query(AftersaleReview)
            .filter(AftersaleReview.aftersale_id.in_(as_ids))
            .order_by(AftersaleReview.created_at.desc(), AftersaleReview.id.desc())
            .all()
        ):
            latest_review.setdefault(rv.aftersale_id, rv)

    items: list[dict[str, Any]] = []
    for ref in page_refs:
        if ref.kind == "aftersale":
            a = aftersales.get(int(ref.record_id))
            q = qualities.get(int(ref.quality_id)) if ref.quality_id is not None else None
            if a is not None:
                items.append(_assemble_review_item(a, q, orders, users, latest_review))
        else:
            q = qualities.get(int(ref.record_id))
            if q is not None:
                items.append(_assemble_review_item(None, q, orders, users, latest_review))
    return items, total, safe_page, total_pages
