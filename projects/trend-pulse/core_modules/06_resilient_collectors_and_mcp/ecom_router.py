"""电商双引擎三场景路由器与 Auto-Failover 自动降级实现。

核心职责：
1. 关键词找品（collect）：支持深度档（Zen Search + Top K Detail）与经济档（Monkey.d）选档；
   Zen 搜索日额度触顶或遇风控/超时/空集时，自动降级至 Monkey.d 保底采集；
2. 竞品店铺监控（collect_seller_catalog）：路由至 Zen Seller Catalog Actor，
   按新品/销量监控对标店铺并受店铺与详情双额度保护；
3. 指定爆款深挖（collect_item_details）：路由至 Zen Detail Actor，受详情日额度熔断保护。
"""
import time

from app.collectors.ecom.base_provider import (
    BaseEcomProvider,
    ProviderError,
    ProviderRiskControlError,
    ProviderTimeoutError,
)
from app.collectors.ecom.monkey_d_provider import MonkeyDProvider
from app.collectors.ecom.zen_studio_provider import ZenStudioProvider
from app.config.constants import EcomCrawlMode, EcomProviderTier
from app.config.settings import settings
from app.infrastructure.logging.logger import logger
from app.schemas.collector_schema import (
    EcomCrawlRequest,
    EcomCrawlResult,
    EcomDetailCrawlRequest,
    EcomSellerCrawlRequest,
)

class QuotaExceededError(Exception):
    """当日采集额度触顶，触发熔断保护"""


_ZEN_COOLDOWN_UNTIL: float = 0.0
_ZEN_COOLDOWN_REASON: str = ""


def reset_zen_cooldown() -> None:
    """重置进程内 ZenStudio 熔断冷却状态（供单测或人工恢复使用）。"""
    global _ZEN_COOLDOWN_UNTIL, _ZEN_COOLDOWN_REASON
    _ZEN_COOLDOWN_UNTIL = 0.0
    _ZEN_COOLDOWN_REASON = ""


def _trip_zen_cooldown(reason: str, seconds: float) -> None:
    """触发 ZenStudio 进程内熔断冷却，避免后续请求重复白等。"""
    global _ZEN_COOLDOWN_UNTIL, _ZEN_COOLDOWN_REASON
    _ZEN_COOLDOWN_UNTIL = time.monotonic() + seconds
    _ZEN_COOLDOWN_REASON = reason
    logger.warning(f"[EcomRouter] ZenStudio 进入进程内熔断冷却 {int(seconds)}s | reason={reason}")


class EcomCollectorRouter:
    """淘宝/天猫双引擎三场景路由器（找品 / 查店 / 看款 + 额度熔断 + Auto-Failover）"""
    def __init__(
        self,
        # 参数签名
        # 直接写默认参数zen_provider=ZenStudioProvider()会导致 可变默认参数陷阱：函数定义时创建一次，之后所有调用共享同一个对象，导致状态污染
        zen_provider: BaseEcomProvider | None = None,
        monkey_provider: BaseEcomProvider | None = None,
        zen_daily_max_search: int | None = None,
        zen_daily_max_seller: int | None = None,
        zen_daily_max_detail: int | None = None,
        monkey_daily_max_items: int | None = None,
        enable_circuit_breaker: bool | None = None,
    ) -> None:
        #实际使用时依赖注入，会使用ZenStudioProvider()，而非空的zen_provider
        self._zen_provider = zen_provider or ZenStudioProvider()
        self._monkey_provider = monkey_provider or MonkeyDProvider()
        self._zen_daily_max_search = zen_daily_max_search or settings.ZEN_DAILY_MAX_SEARCH_ITEMS
        self._zen_daily_max_seller = zen_daily_max_seller or settings.ZEN_DAILY_MAX_SELLER_ITEMS
        self._zen_daily_max_detail = zen_daily_max_detail or settings.ZEN_DAILY_MAX_DETAIL_ITEMS
        self._monkey_daily_max_items = monkey_daily_max_items or settings.MONKEY_DAILY_MAX_ITEMS
        self._enable_circuit_breaker = (
            isinstance(self._zen_provider, ZenStudioProvider)
            if enable_circuit_breaker is None
            else enable_circuit_breaker
        )


    def _ensure_quota(self, label: str, used: int, need: int, limit: int) -> None:
        """统一校验当日采集额度，超额即抛出 QuotaExceededError 熔断保护账单。"""
        if used + need > limit:
            raise QuotaExceededError(
                f"{label} 当日额度触顶: used={used}, request={need}, limit={limit}"
            )

    def _cap_detail_top_k(self,requested_top_k:int,usage:dict[str,int])->int:
        """按当日剩余详情额度动态裁剪 enrich_top_k，避免详情调用超额。
        精细采集用detail爬虫消耗较高
        """
        used_detail=usage.get("zen_detail",0)
        remaining=max(self._zen_daily_max_detail-used_detail,0)
        effective = min(requested_top_k, remaining)
        if effective < requested_top_k:
            logger.warning(
                f"[EcomRouter] Zen 详情日额度不足，自动裁剪 enrich_top_k: "
                f"{requested_top_k} -> {effective}"
            )
        return effective

    def _run_monkey(
        self,
        request: EcomCrawlRequest,
        usage: dict[str, int],
        *,
        is_fallback: bool,
        fallback_reason: str | None = None,
    ) -> EcomCrawlResult:
        """执行 Monkey.d 采集（供主动选档与主源降级复用），执行前强制校验日额度"""
        self._ensure_quota(
            "Monkey.d",
            used=usage.get("monkey_items", 0),
            need=request.max_items,
            limit=self._monkey_daily_max_items,
        )

        if is_fallback:
            logger.warning(
                f"[EcomRouter] 触发 Auto-Failover 降级至 Monkey.d | keyword={request.keyword!r} "
                f"reason={fallback_reason}"
            )

        products = self._monkey_provider.search_products(
            keyword=request.keyword,
            category_root=request.category_root,
            max_items=request.max_items,
            enrich_top_k=0,
            sort_by=request.sort_by,
        )
        return EcomCrawlResult(
            crawl_mode=EcomCrawlMode.KEYWORD_SEARCH,
            target_label=request.keyword,
            keyword=request.keyword,
            category_root=request.category_root,
            requested_provider=request.preferred_tier,
            actual_provider=EcomProviderTier.MONKEY_D,
            is_fallback=is_fallback,
            fallback_reason=fallback_reason,
            fetched_count=len(products),
            detail_enriched_count=0,
            products=products,
        )

    def collect(
        self,
        request: EcomCrawlRequest,
        quota_usage: dict[str, int] | None = None,
    ) -> EcomCrawlResult:
        """场景一（找品）：全网关键词搜索（含选档、日限额熔断与 Auto-Failover）"""
        usage = quota_usage or {"zen_search": 0, "zen_seller": 0, "zen_detail": 0, "monkey_items": 0}
        logger.info(
            f"[EcomRouter] 关键词采集请求 | keyword={request.keyword!r} tier={request.preferred_tier} "
            f"max_items={request.max_items} enrich_top_k={request.enrich_top_k} usage={usage}"
        )

        if request.preferred_tier == EcomProviderTier.MONKEY_D:
            return self._run_monkey(request, usage, is_fallback=False)

        used_zen_search = usage.get("zen_search", 0)
        if used_zen_search + request.max_items > self._zen_daily_max_search: #每日额度触顶后更换为Monkey.d
            return self._run_monkey(
                request,
                usage,
                is_fallback=True,
                fallback_reason="zen_daily_search_quota_exceeded",
            )

        if self._enable_circuit_breaker and time.monotonic() < _ZEN_COOLDOWN_UNTIL:
            return self._run_monkey(
                request,
                usage,
                is_fallback=True,
                fallback_reason=f"zen_circuit_open: {_ZEN_COOLDOWN_REASON}",
            )

        effective_top_k = self._cap_detail_top_k(request.enrich_top_k, usage) #最多精细采集的条数，避免详情调用超额

        try:
            products = self._zen_provider.search_products(
                keyword=request.keyword,
                category_root=request.category_root,
                max_items=request.max_items,
                enrich_top_k=effective_top_k,
                sort_by=request.sort_by,
                tmall_only=request.tmall_only,  #是否仅筛选天猫旗舰店
            )
        except (ProviderRiskControlError, ProviderTimeoutError, ProviderError) as exc:
            reason = f"{type(exc).__name__}: {exc}"
            if self._enable_circuit_breaker:
                lowered = str(exc).lower()
                if "free_tier_exhausted" in lowered or "free plan" in lowered:
                    _trip_zen_cooldown("free_tier_exhausted", 21600.0)
                elif isinstance(exc, ProviderTimeoutError):
                    _trip_zen_cooldown("zen_timeout", 600.0)
            return self._run_monkey(request, usage, is_fallback=True, fallback_reason=reason) #报错降级换monkey.d爬取数据

        if not products:  #没有采集到数据时，触发Auto-Failover降级至Monkey.d
            return self._run_monkey(
                request,
                usage,
                is_fallback=True, #降级标志
                fallback_reason="zen_empty_result",
            )

        enriched_cnt = sum(1 for p in products if p.detail_enriched)  #精细采集的数量
        return EcomCrawlResult(
            crawl_mode=EcomCrawlMode.KEYWORD_SEARCH,
            target_label=request.keyword,
            keyword=request.keyword,
            category_root=request.category_root,
            requested_provider=request.preferred_tier,
            actual_provider=EcomProviderTier.ZEN_STUDIO,
            is_fallback=False,
            fallback_reason=None,
            fetched_count=len(products),
            detail_enriched_count=enriched_cnt,
            products=products,
        )

    def collect_seller_catalog(
            self,
            request: EcomSellerCrawlRequest,
            quota_usage: dict[str, int] | None = None,
    ) -> EcomCrawlResult:
        """场景二（查店）：对标竞品店铺上新与整店目录监控（Zen Seller Catalog）
        写法与场景一一致
        """
        usage = quota_usage or {"zen_search": 0, "zen_seller": 0, "zen_detail": 0, "monkey_items": 0}
        self._ensure_quota(
            "Zen Seller",
            used=usage.get("zen_seller", 0),
            need=request.max_items,
            limit=self._zen_daily_max_seller,
        )

        effective_top_k = self._cap_detail_top_k(request.enrich_top_k, usage)
        logger.info(
            f"[EcomRouter] 竞品店铺采集请求 | sellers={request.sellers} sort={request.sort_by} "
            f"max_items={request.max_items} enrich_top_k={effective_top_k}"
        )

        products = self._zen_provider.fetch_seller_products(
            sellers=request.sellers,
            category_root=request.category_root,
            max_items=request.max_items,
            enrich_top_k=effective_top_k,
            sort_by=request.sort_by,
        )
        enriched_cnt = sum(1 for p in products if p.detail_enriched)
        target_label = f"seller:{request.sellers[0][:40]}"
        return EcomCrawlResult(
            crawl_mode=EcomCrawlMode.SELLER_CATALOG,
            target_label=target_label,
            keyword=target_label,
            category_root=request.category_root,
            requested_provider=EcomProviderTier.ZEN_STUDIO,
            actual_provider=EcomProviderTier.ZEN_STUDIO,
            is_fallback=False,
            fallback_reason=None,
            fetched_count=len(products),
            detail_enriched_count=enriched_cnt,
            products=products,
        )

    def collect_item_details(
            self,
            request: EcomDetailCrawlRequest,
            quota_usage: dict[str, int] | None = None,
    ) -> EcomCrawlResult:
        """场景三（看款）：指定爆款单品深度解析（SKU 矩阵 + 材质属性 + 买家评价）"""
        usage = quota_usage or {"zen_search": 0, "zen_seller": 0, "zen_detail": 0, "monkey_items": 0}
        self._ensure_quota(
            "Zen Detail",
            used=usage.get("zen_detail", 0),
            need=len(request.items),
            limit=self._zen_daily_max_detail,
        )

        logger.info(
            f"[EcomRouter] 指定爆款深挖请求 | items_count={len(request.items)} "
            f"fetch_reviews={request.fetch_reviews}"
        )

        products = self._zen_provider.fetch_item_details(
            items=request.items,
            category_root=request.category_root,
            source_keyword=request.source_keyword,
            fetch_reviews=request.fetch_reviews,
            max_reviews_per_item=request.max_reviews_per_item,
        )
        target_label = request.source_keyword or f"detail:{len(request.items)}_items"
        return EcomCrawlResult(
            crawl_mode=EcomCrawlMode.ITEM_DETAIL,
            target_label=target_label,
            keyword=request.source_keyword,
            category_root=request.category_root,
            requested_provider=EcomProviderTier.ZEN_STUDIO,
            actual_provider=EcomProviderTier.ZEN_STUDIO,
            is_fallback=False,
            fallback_reason=None,
            fetched_count=len(products),
            detail_enriched_count=len(products),
            products=products,
        )




