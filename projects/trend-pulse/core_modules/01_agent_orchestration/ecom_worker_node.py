"""Ecommerce Data Worker 节点（只读电商 Text-to-SQL + 2次自纠错 + Python 统计）。
 产出并写入 state["ecom_stats_summary"]
 包含价格带、B/C占比、CR5、按标签聚合表、差评痛点、ECharts 图表。
 输出结果包含价格带、B/C占比、CR5、按标签聚合表、差评痛点、ECharts 图表。

架构铁律落地：
1. 领域物理隔离：在 sql_guard 白名单之外，二次拦截所有非电商域表（禁止查 brand_runway_*）；
2. 自纠错闭环：初生 SQL + 最多 2 次错误反馈重写，历史记录全部记入 ecom_sql_history；
3. 零心算统计：全部指标（价格带、B/C占比、CR5、按标签聚合表、差评痛点、ECharts）由 Python 算出。
"""

import asyncio
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

import sqlglot
from sqlglot import exp

from app.agents.nodes.planner_node import sanitize_taobao_keyword
from app.agents.state import TrendPulseState
from app.agents.tools.live_crawl_tool import run_live_ecom_crawl_tool
from app.agents.tools.sql_guard import UnsafeSqlError, run_readonly_query, validate_readonly_sql
from app.agents.tools.stats_calculator import (
    build_price_band_echarts,
    compute_channel_share,
    compute_cr5,
    compute_price_band_distribution,
)
from app.config.constants import (
    ECOM_MIN_CONFIDENT_SAMPLE_SIZE,
    CategoryRoot,
    EcomProviderTier,
)
from app.infrastructure.llm.llm_factory import LlmClientError, TextLlmClient, get_main_llm
from app.infrastructure.llm.prompt_loader import load_prompt
from app.infrastructure.logging.logger import logger
from app.knowledge.metric_glossary_loader import METRIC_GLOSSARY_DOCS
from app.tagging.vision_client import VisionParseError, extract_json_dict

ECOM_ONLY_TABLES = {
    "product_info",
    "product_daily_snapshot",  # 电商日销快照
    "product_sku_variant",  # 电商 SKU 变体
    "product_insight_tag",  # 电商洞察标签
    "design_tag_taxonomy",  # 设计标签分类
}


def validate_ecom_domain_sql(sql: str) -> str:
    """校验 SQL 只读安全性并强制隔离至电商域业务表。"""
    safe_sql = validate_readonly_sql(sql)  # 校验 SQL 语句安全性
    tree = sqlglot.parse(safe_sql, read="mysql")[0]  # 解析 SQL 语法树
    assert tree is not None  # 确保语法树解析成功，主要用来消掉“可能为 None”的黄线提示
    cte_names = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    for tbl in tree.find_all(exp.Table):
        if tbl.name and tbl.name not in ECOM_ONLY_TABLES | cte_names:  # tbl存在但不在电商域表或CTE名称中
            raise UnsafeSqlError(f"电商 Worker 禁止跨库访问非电商表: {tbl.name}")
    return safe_sql


def _ecom_glossary_context() -> str:
    return "\n\n".join(d["text"] for d in METRIC_GLOSSARY_DOCS if d["domain"] == "ecom")


def _aggregate_by_style_shape(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (sub_style, shape_feature) 聚合电商商品数、总销量、均价与 CR5，供四象限对撞使用。"""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        style = str(row.get("sub_style") or "").strip()
        shape = str(row.get("shape_feature") or "").strip()
        if style and shape:
            groups[(style, shape)].append(row)

    agg_list: list[dict[str, Any]] = []
    for (style, shape), items in groups.items():
        total_sales = sum(max(0, int(i.get("sales_count") or 0)) for i in items)
        prices = [float(i["effective_price"]) for i in items if i.get("effective_price") is not None]
        avg_price = round(sum(prices) / len(prices), 2) if prices else 0.0
        agg_list.append(
            {
                "sub_style": style,  # 子样式
                "shape_feature": shape,  # 形状特征
                "item_count": len(items),  # 商品数
                "total_sales": total_sales,  # 总销量
                "avg_price": avg_price,  # 均价
                "cr5": compute_cr5(items),
            }
        )
    return sorted(agg_list, key=lambda x: (-x["total_sales"], -x["item_count"]))


def _extract_top_painpoints(rows: list[dict[str, Any]], top_n: int = 5) -> list[dict[str, Any]]:
    """统计电商样本的高频差评痛点 Top N。"""
    counter: Counter[str] = Counter()  #计数器：键是痛点文本(str)，值是出现次数(int)；
    for row in rows:
        pts = row.get("negative_points_json")  # 差评痛点JSON
        if isinstance(pts, list):
            for p in pts:
                text = str(p).strip()  # 痛点文本
                if text:
                    counter[text] += 1
    #most_common(top_n)：按计数从高到低返回前 top_n 个
    return [{"painpoint": k, "count": v} for k, v in counter.most_common(top_n)]


def _product_dict_to_stat_row(p: dict[str, Any]) -> dict[str, Any]:
    """将实时采集返回的 NormalizedEcomProduct 字典转为与 SQL 查询同构的统计行。"""
    return {
        "item_id": p.get("item_id"),
        "title": p.get("title"),
        "main_image_url": p.get("main_image_url"),
        "detail_url": p.get("detail_url"),
        "effective_price": float(p["effective_price"]) if p.get("effective_price") is not None else 0.0,
        "price_type": p.get("price_type") or "list",
        "is_tmall": 1 if p.get("is_tmall") else 0,
        "shop_name": p.get("shop_name"),
        "sales_count": int(p.get("sales_count") or 0),
        "sub_style": None,
        "shape_feature": None,
        "structure_feature": None,
        "color_primary": None,
        "hot_sku_color": p.get("hot_sku_color"),
        "material_primary": None,
        "negative_points_json": [],
    }


def create_ecom_worker_node(
    llm_client: TextLlmClient | None = None,
    sql_executor: Callable[[str], list[dict[str, Any]]] | None = None,
    live_crawler: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    live_crawl_timeout_secs: float = 90.0,
) -> Callable[[TrendPulseState], Awaitable[dict[str, Any]]]:
    """构建 Ecommerce Data Worker 异步节点（支持注入 Mock LLM / SQL / 实时爬虫 Tool）。
    SQL 生成与执行部分：
    1. SQL 生成：使用 LLM 生成 SQL 语句；
    2. SQL 执行：使用 SQL 执行器执行 SQL 语句并返回结果；
    3. SQL 自纠错：如果 SQL 执行失败，将错误信息反馈给 LLM，并生成修正后的 SQL 语句，最多自纠错 2 次；
    4. 按需联动实时爬虫 Tool：当用户开启 allow_live_crawl 且 (明确要求现查 或 本地样本<3款) 时，
       抓回内存态商品合并参与统计，同时放入 staged_ecom_products 供前端人工筛选入库。
    """
    client = llm_client or get_main_llm()
    executor = sql_executor or run_readonly_query
    crawler = live_crawler or run_live_ecom_crawl_tool

    async def ecom_worker_node(state: TrendPulseState) -> dict[str, Any]:
        sub_q = state.get("ecom_sub_question") or state.get("user_query", "")
        cat_filter = state.get("category_filter") or "不限"
        glossary = _ecom_glossary_context()   #术语表；词汇表

        sql_history: list[str] = []
        rows: list[dict[str, Any]] = []
        warnings: list[str] = []
        token_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        error_feedback = "无"

        if client.is_configured:
            # 最多 3 次尝试：初次生成 + 最多 2 次报错自纠错
            for attempt in range(3):
                try:
                    sys_prompt = load_prompt(
                        "sql_ecom_v1",
                        glossary_context=glossary,
                        sub_question=sub_q,
                        category_filter=cat_filter,
                        error_feedback=error_feedback,
                    )
                    resp = await client.acomplete(
                        system_prompt=sys_prompt,
                        user_prompt=f"请为电商统计子问题生成单条只读 SQL（第 {attempt + 1} 次）：{sub_q}",
                        temperature=0.0,
                    )
                    token_usage["input_tokens"] += resp.input_tokens
                    token_usage["output_tokens"] += resp.output_tokens
                    token_usage["total_tokens"] += resp.total_tokens

                    raw_sql = str(extract_json_dict(resp.content).get("sql") or "").strip()
                    safe_sql = validate_ecom_domain_sql(raw_sql)
                    sql_history.append(safe_sql)
                    rows = executor(safe_sql)
                    break
                except (LlmClientError, VisionParseError, UnsafeSqlError, Exception) as exc:
                    error_feedback = f"上次尝试失败（{type(exc).__name__}）: {exc}"
                    logger.warning(f"[EcomWorker] 第 {attempt + 1} 次 SQL 生成/执行失败: {exc}")
                    if attempt == 2:
                        warnings.append(f"电商 SQL 经 2 次自纠错后仍未成功执行：{exc}")

        allow_live = bool(state.get("allow_live_crawl"))
        need_live = bool(state.get("need_live_crawl"))
        data_source = "local_db"
        staged_products: list[dict[str, Any]] = []
        staged_meta: dict[str, Any] | None = None

        if allow_live and (need_live or len(rows) < ECOM_MIN_CONFIDENT_SAMPLE_SIZE):
            crawl_params = state.get("live_crawl_params") or {}
            raw_kw = str(crawl_params.get("keyword") or "").strip() or sub_q[:30]
            raw_cat = crawl_params.get("category_root") or state.get("category_filter") or CategoryRoot.WOMEN_SHOES.value
            try:
                cat_enum = CategoryRoot(raw_cat)
            except ValueError:
                cat_enum = CategoryRoot.WOMEN_SHOES
            crawl_kw = sanitize_taobao_keyword(raw_kw, cat_enum.value)
            crawl_sort = str(crawl_params.get("sort_by") or "sales")
            crawl_max = int(state.get("live_crawl_max_items") or 20)
            try:
                live_res = await asyncio.wait_for(
                    crawler(
                        keyword=crawl_kw,
                        category_root=cat_enum,
                        sort_by=crawl_sort,
                        max_items=crawl_max,
                    ),
                    timeout=live_crawl_timeout_secs,
                )
                raw_prods = live_res.get("products") or []
                if raw_prods:
                    staged_products = list(raw_prods)
                    staged_meta = live_res.get("meta") or {}
                    live_rows = [_product_dict_to_stat_row(p) for p in staged_products]
                    if need_live or not rows:
                        rows = live_rows
                        data_source = "live_crawl"
                    else:
                        seen_ids = {str(r.get("item_id")) for r in rows if r.get("item_id")}
                        for lr in live_rows:
                            if str(lr.get("item_id")) not in seen_ids:
                                rows.append(lr)
                        data_source = "hybrid"
                    if staged_meta.get("actual_provider") == EcomProviderTier.MONKEY_D.value:
                        warnings.append(
                            "本次实时采集因主源受限已切换经济备源（不含具体销量数字），价格带与渠道分布有效，如需销量与评价请入库后点击「开启深挖」"
                        )
                else:
                    warnings.append(f"实时搜索关键词「{crawl_kw}」暂未抓回有效商品，已基于本地库输出结论")
            except TimeoutError:
                logger.warning(f"[EcomWorker] 实时爬虫超时 (>{live_crawl_timeout_secs}s)，自动降级仅用本地结果")
                warnings.append(
                    f"实时查淘宝超时（>{int(live_crawl_timeout_secs)}s），已自动降级基于本地库存输出分析"
                )
            except Exception as exc:
                logger.warning(f"[EcomWorker] 实时爬虫 Tool 调用失败，降级仅用本地结果: {exc}")
                warnings.append(f"实时查淘宝暂未成功（{exc}），已基于本地库存输出分析")

        sample_count = len(rows)
        is_small_sample = sample_count < ECOM_MIN_CONFIDENT_SAMPLE_SIZE
        price_bands = compute_price_band_distribution(rows)  #返回所在价格带销售信息
        channel_share = compute_channel_share(rows)  #返回b店c店销量占比
        cr5 = None if is_small_sample else compute_cr5(rows)  # 样本不足 10 款时禁止输出误导性 CR5
        ecom_tag_agg = _aggregate_by_style_shape(rows)  #返回按标签聚合的商品数、总销量、均价与 CR5
        top_painpoints = _extract_top_painpoints(rows)  #返回高频差评痛点Top N
        charts = [build_price_band_echarts(price_bands)] if rows else []  #销量分布图表

        combined_query = f"{state.get('user_query', '')} {sub_q}"
        asks_deep_fields = any(
            kw in combined_query
            for kw in ("差评", "槽点", "痛点", "断码", "sku", "SKU", "退货")
        )
        has_hot_sku_color = any(bool(r.get("hot_sku_color")) for r in rows)
        if asks_deep_fields and (
            not rows or data_source == "live_crawl" or (not top_painpoints and not has_hot_sku_color)
        ):
            warnings.append(
                "提示：SKU 断码热销色与买家差评槽点仅基于「已入库并完成开启深挖」的淘宝商品数据生成；"
                "决策台无入库深挖数据时，实时检索仅拉取基础行情（价格带、销量与天猫/C店占比），"
                "如需差评与断码分析请先在「数据采集中心」将候选款入库并点击「开启深挖」。"
            )

        ranked_rows = sorted(rows, key=lambda r: int(r.get("sales_count") or 0), reverse=True)
        top_cards = [
            {
                "item_id": r.get("item_id"),
                "title": r.get("title"),
                "main_image_url": r.get("main_image_url"),
                "detail_url": r.get("detail_url"),
                "effective_price": float(r["effective_price"]) if r.get("effective_price") is not None else 0.0,
                "sales_count": int(r.get("sales_count") or 0),
                "is_tmall": bool(r.get("is_tmall")),
                "shop_name": r.get("shop_name"),
                "hot_sku_color": r.get("hot_sku_color"),
            }
            for r in ranked_rows[:6]
        ]

        summary = {
            "sample_count": sample_count,
            "sample_confidence": "low" if is_small_sample else "sufficient",
            "cr5_reliable": not is_small_sample,
            "data_source": data_source,
            "price_bands": price_bands,
            "channel_share": channel_share,
            "cr5": cr5,
            "ecom_tag_agg": ecom_tag_agg,
            "top_painpoints": top_painpoints,  # 高频差评痛点Top N
            "top_products_preview": top_cards[:5],
        }
        logger.info(
            f"[EcomWorker] 执行完成 | source={data_source} sql_count={len(sql_history)} "
            f"samples={len(rows)} staged={len(staged_products)} cr5={cr5}"
        )
        # 返回电商 SQL 历史、样本数、统计摘要、图表、Top 产品卡片、暂存商品、警告信息与 Token 使用情况
        return {
            "ecom_sql_history": sql_history,
            "ecom_sample_count": len(rows),
            "ecom_data_source": data_source,
            "ecom_stats_summary": summary,
            "ecom_charts": charts,
            "top_product_cards": top_cards,
            "staged_ecom_products": staged_products,
            "staged_crawl_meta": staged_meta,
            "warnings": warnings,
            "token_usage": token_usage,
        }

    return ecom_worker_node


ecom_worker_node = create_ecom_worker_node()
