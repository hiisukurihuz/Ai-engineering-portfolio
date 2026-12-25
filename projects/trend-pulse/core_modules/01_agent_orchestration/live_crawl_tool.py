"""Agent 专用实时淘宝采集受控 Tool（只读暂存，不直接写商品主表）。

核心约束：
1. 复用 EcomCollectorRouter，受当日配额熔断（Zen -> Monkey.d 自动降级）与 crawl_task_log 账本约束；
2. 仅执行搜索预览（enrich_top_k=0），单次条数上限控制在 50 以内，防超长等待与误烧额度；
3. 严禁写入 product_info / product_daily_snapshot，返回内存态标准化商品列表给 Worker 统计与前端暂存选框。
"""

import asyncio
from typing import Any

from app.collectors.ecom.ecom_router import EcomCollectorRouter
from app.config.constants import CategoryRoot, EcomProviderTier
from app.infrastructure.database.session import RwSessionLocal
from app.repositories.task_session_repo import (
    create_crawl_task_log,
    finish_crawl_task_log,
    get_daily_quota_usage,
)
from app.schemas.collector_schema import EcomCrawlRequest

_VALID_SORTS = {"relevance", "sales", "highest_price", "lowest_price"}


def _run_live_crawl_sync(
    *,
    keyword: str,
    category_root: CategoryRoot,
    sort_by: str = "sales",
    max_items: int = 20,
    router: EcomCollectorRouter | None = None,
) -> dict[str, Any]:
    """同步执行路由采集并仅记任务账本（供 asyncio.to_thread 调用）。"""
    safe_kw = keyword.strip()[:100] or ("连衣裙" if category_root == CategoryRoot.WOMEN_CLOTHING else "女鞋")
    safe_sort = sort_by if sort_by in _VALID_SORTS else "sales"
    safe_max = min(max(5, int(max_items or 20)), 50)

    request = EcomCrawlRequest(
        keyword=safe_kw,
        category_root=category_root,
        max_items=safe_max,
        sort_by=safe_sort,  # type: ignore[arg-type]
        preferred_tier=EcomProviderTier.ZEN_STUDIO,
        enrich_top_k=0,
        trigger_type="manual",
    )
    active_router = router or EcomCollectorRouter()

    with RwSessionLocal() as db:
        usage = get_daily_quota_usage(db)
        log = create_crawl_task_log(
            db,
            trigger_type="manual",
            keyword=request.keyword,
            preferred_provider=EcomProviderTier.ZEN_STUDIO,
            domain="ecom",
        )
        db.commit()
        try:
            result = active_router.collect(request, quota_usage=usage)
            finish_crawl_task_log(
                db,
                log.task_id,
                status="success",
                actual_provider=result.actual_provider,
                is_fallback=result.is_fallback,
                fallback_reason=result.fallback_reason,
                search_count=result.fetched_count,
                detail_count=0,
            )
            db.commit()
            return {
                "products": [p.model_dump(mode="json") for p in result.products],
                "meta": {
                    "task_id": log.task_id,
                    "target_label": result.target_label,
                    "requested_provider": result.requested_provider.value,
                    "actual_provider": result.actual_provider.value,
                    "is_fallback": result.is_fallback,
                    "fallback_reason": result.fallback_reason,
                    "fetched_count": result.fetched_count,
                },
            }
        except Exception as exc:
            db.rollback()
            finish_crawl_task_log(db, log.task_id, status="failed", error_msg=str(exc))
            db.commit()
            raise


async def run_live_ecom_crawl_tool(
    *,
    keyword: str,
    category_root: CategoryRoot,
    sort_by: str = "sales",
    max_items: int = 20,
    router: EcomCollectorRouter | None = None,
) -> dict[str, Any]:
    """异步封装：在工作线程执行实时采集并返回暂存商品与采集元信息。"""
    return await asyncio.to_thread(
        _run_live_crawl_sync,
        keyword=keyword,
        category_root=category_root,
        sort_by=sort_by,
        max_items=max_items,
        router=router,
    )
