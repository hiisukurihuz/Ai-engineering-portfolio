"""多模态质量核验业务编排（滑动窗口限流 + 三段式事务分离）。"""

import random
from pathlib import Path
from typing import Optional

from fastapi import HTTPException, UploadFile
from starlette.concurrency import run_in_threadpool

from app.config.constants import AFTERSALE_TYPE_MAP, QUALITY_ALLOWED_MIME
from app.config.settings import settings
from app.infrastructure.database.session import session_scope, utcnow
from app.infrastructure.logging.logger import logger
from app.infrastructure.redis.guards import check_vision_rate_limit
from app.infrastructure.safety.content_safety import filter_sensitive_words
from app.models.order_aftersale_models import OrderInfor
from app.models.user_models import UserInfor
from app.repositories import order_repo, quality_repo
from app.schemas.common import fmt_dt
from app.schemas.quality_schema import (
    QualityMineItem,
    QualityMineListResponse,
    QualitySubmitResponse,
)
from app.services.vision_service import verify_quality_image

_LINKABLE_INTENTS = {k: v for k, v in AFTERSALE_TYPE_MAP.items() if k in ("refund", "exchange")}


def _gen_check_no() -> str:
    return f"QC{utcnow().strftime('%Y%m%d%H%M%S')}{random.randint(100, 999)}"


def _check_order_owned_sync(user_id: int, order_no: str) -> Optional[OrderInfor]:
    if not order_no:
        return None
    with session_scope() as db:
        order = order_repo.get_order_by_no(db, user_id=user_id, order_no=order_no)
        if order is None:
            raise HTTPException(status_code=400, detail="未查询到该订单号，或该订单不属于当前账号")
        return order


def _save_quality_image(image_bytes: bytes, suffix: str, check_no: str) -> str:
    """按年月目录落盘图片并返回相对路径（服务端命名彻底杜绝路径穿越）。"""
    month_dir = utcnow().strftime("%Y%m")
    rel_path = f"{month_dir}/{check_no}{suffix}"
    target = Path(settings.QUALITY_UPLOAD_DIR) / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(image_bytes)
    return rel_path


def _persist_quality_sync(
    *,
    check_no: str,
    user_id: int,
    order: Optional[OrderInfor],
    order_no: str,
    intent: str,
    safe_content: str,
    image_rel_path: str,
    image_mime: str,
    verdict: dict,
) -> tuple[int, str, str, str]:
    with session_scope() as db:
        qc, aftersale_no, skip_reason = quality_repo.create_quality_with_optional_aftersale(
            db,
            check_no=check_no,
            user_id=user_id,
            order=order,
            order_no=order_no,
            intent=intent,
            safe_content=safe_content,
            image_rel_path=image_rel_path,
            image_mime=image_mime,
            verdict=verdict,
        )
        return int(qc.id), fmt_dt(qc.created_at), aftersale_no, skip_reason


async def submit_quality_check(
    *,
    user: UserInfor,
    image: UploadFile,
    order_no: str,
    content: str,
    intent: str,
) -> QualitySubmitResponse:
    """执行限流检查、参数校验、三段式图片核验与事务落库。"""
    # 1. 滑动窗口限流：超限立即返回 429，不保存图片也不消耗 VLM 算力
    allowed, _remaining = await run_in_threadpool(check_vision_rate_limit, int(user.id))
    if not allowed:
        logger.warning("视觉核验触发滑动窗口限流 | uid=%s | user=%s", user.id, user.username)
        raise HTTPException(
            status_code=429,
            detail=f"图片核验提交过于频繁，请在 {settings.VISION_RATE_LIMIT_WINDOW} 秒后再试",
        )

    # 2. 参数清洗与敏感词脱敏
    safe_content = filter_sensitive_words((content or "").strip())
    clean_order_no = (order_no or "").strip()
    clean_intent = (intent or "").strip().lower()

    if clean_intent and clean_intent not in _LINKABLE_INTENTS:
        raise HTTPException(status_code=400, detail="intent 只能是 refund / exchange，或留空")
    if not safe_content:
        raise HTTPException(status_code=400, detail="请描述您遇到的质量问题")
    if not image or not image.filename:
        raise HTTPException(status_code=400, detail="请上传商品问题照片")

    mime = (image.content_type or "").lower()
    suffix = QUALITY_ALLOWED_MIME.get(mime)
    if not suffix:
        raise HTTPException(status_code=400, detail="图片格式不支持，仅支持 JPG / PNG / WebP")

    image_bytes = await image.read()
    if not image_bytes:
        raise HTTPException(status_code=400, detail="图片内容为空")
    if len(image_bytes) > settings.QUALITY_MAX_IMAGE_SIZE:
        raise HTTPException(status_code=400, detail="图片过大，最大支持 5MB")

    # 3. Stage 1：短事务校验订单归属
    order = await run_in_threadpool(_check_order_owned_sync, int(user.id), clean_order_no)

    # 4. Stage 2：事务外落盘图片并调用 VLM（避免连接池长占位）
    check_no = _gen_check_no()
    image_rel_path = await run_in_threadpool(_save_quality_image, image_bytes, suffix, check_no)
    verdict = await run_in_threadpool(verify_quality_image, image_bytes, mime, safe_content)

    # 5. Stage 3：短事务写入核验结果与（可选）关联售后单
    qc_id, created_at, aftersale_no, skip_reason = await run_in_threadpool(
        _persist_quality_sync,
        check_no=check_no,
        user_id=int(user.id),
        order=order,
        order_no=clean_order_no,
        intent=clean_intent,
        safe_content=safe_content,
        image_rel_path=image_rel_path,
        image_mime=mime,
        verdict=verdict,
    )

    detail = "已提交管理员人工审批，请等待审核结果"
    if clean_intent and order is not None:
        if skip_reason:
            detail = skip_reason
        else:
            detail = (
                f"质量核验与{_LINKABLE_INTENTS[clean_intent]}申请已一起提交"
                f"（售后单号：{aftersale_no}），等待管理员人工审批"
            )

    logger.info(
        "质量核验提交成功 | uid=%s | check_no=%s | consistency=%s | vision_ok=%s | aftersale=%s",
        user.id,
        check_no,
        verdict.get("consistency"),
        verdict.get("vision_ok"),
        aftersale_no or "无",
    )
    return QualitySubmitResponse(
        id=qc_id,
        check_no=check_no,
        order_no=clean_order_no,
        aftersale_no=aftersale_no,
        consistency=str(verdict.get("consistency") or "无法判断"),
        vision_ok=bool(verdict.get("vision_ok")),
        review_status="待审批",
        created_at=created_at,
        detail=detail,
    )


def list_my_quality_checks_sync(
    *,
    user_id: int,
    review_status: str,
    page: int,
    page_size: int,
) -> QualityMineListResponse:
    """分页读取当前用户的质量核验记录（仅展示判定结论与审批状态）。"""
    with session_scope() as db:
        rows, total, safe_page, total_pages = quality_repo.list_user_quality_checks_paginated(
            db,
            user_id=user_id,
            review_status=review_status,
            page=page,
            page_size=page_size,
        )
        items = [
            QualityMineItem(
                id=int(row.id),
                check_no=row.check_no,
                order_no=row.order_no or "",
                complaint_content=row.complaint_content,
                consistency=row.consistency,
                vision_ok=bool(row.vision_ok),
                review_status=row.review_status,
                review_remark=row.review_remark or "",
                reviewed_at=fmt_dt(row.reviewed_at),
                created_at=fmt_dt(row.created_at),
            )
            for row in rows
        ]
        return QualityMineListResponse(
            results=items,
            total=total,
            page=safe_page,
            page_size=page_size,
            total_pages=total_pages,
        )
