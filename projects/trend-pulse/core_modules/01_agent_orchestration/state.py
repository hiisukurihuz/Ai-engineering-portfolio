"""LangGraph 智能决策核心状态机状态定义。

采用 TypedDict 显式管理 Planner -> Workers -> Critic -> Reporter 之间的数据流转，
确保电商域与秀场域结果物理分字段存放，仅在 Critic 阶段按统一标签做 Python 交叉对撞。
为 Mode C 双 Worker 并行汇聚字段（warnings / token_usage）配置确定性 Reducer。
"""

from typing import Annotated, Any, TypedDict

from app.config.constants import AnalysisMode


def merge_warnings(left: list[str] | None, right: list[str] | None) -> list[str]:
    """保序去重合并并行节点产生的告警列表。"""
    merged: list[str] = []  # 合并告警
    seen: set[str] = set()  # 记录已见过的告警
    for item in [*(left or []), *(right or [])]:  # *把 left 和 right 里的元素逐个展开，拼成一个新列表，然后遍历
        if item and item not in seen:
            seen.add(item)
            merged.append(item)
    return merged


def merge_token_usage(left: dict[str, int] | None, right: dict[str, int] | None) -> dict[str, int]:
    """累加并行或串行节点的 Token 消耗明细。"""
    base = dict(left or {})
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        base[key] = int(base.get(key, 0)) + int((right or {}).get(key, 0))
    return base


class TrendPulseState(TypedDict, total=False):
    """TrendPulse 多智能体编排全局共享状态。"""

    # 输入上下文
    session_id: str
    user_id: str
    user_query: str
    category_filter: str | None
    uploaded_image_url: str | None
    conversation_history: list[dict[str, str]]
    allow_live_crawl: bool
    live_crawl_max_items: int
    report_depth: str

    # 1. Planner 路由与子任务拆解产出
    analysis_mode: AnalysisMode | str
    task_intent: str
    ecom_sub_question: str | None
    runway_sub_question: str | None
    target_season: str | None
    need_live_crawl: bool
    live_crawl_params: dict[str, Any] | None

    # 2a. Ecommerce Worker 产出（仅查电商域，物理隔离）
    ecom_sql_history: list[str]
    ecom_sample_count: int
    ecom_data_source: str
    ecom_stats_summary: dict[str, Any]   #电商体检汇总字典
    ecom_charts: list[dict[str, Any]]   #电商体检图表列表
    top_product_cards: list[dict[str, Any]]   #电商体检Top产品卡片列表
    staged_ecom_products: list[dict[str, Any]]   #AI实时抓取但未写主库的候选暂存商品
    staged_crawl_meta: dict[str, Any] | None

    # 2b. Runway & Trend Worker 产出（仅查秀场域 + Chroma + Trend MCP）
    runway_sql: str | None
    runway_sample_count: int
    runway_consensus_tags: list[dict[str, Any]]   #秀场高共识元素列表
    runway_charts: list[dict[str, Any]]   #秀场分析图表列表
    runway_look_cards: list[dict[str, Any]]   #秀场Look卡片列表
    trend_citations: list[dict[str, Any]]   #趋势引证列表

    # 3. Critic 核验与交叉对撞产出
    quadrant_matrix: list[dict[str, Any]]   #四象限分析矩阵
    warnings: Annotated[list[str], merge_warnings]
    critic_passed: bool
    retry_count: int

    # 4. Reporter 最终报告与二期预留契约产出
    final_report_md: str
    design_briefs: list[dict[str, Any]]

    # 运行审计与成本统计
    token_usage: Annotated[dict[str, int], merge_token_usage]
