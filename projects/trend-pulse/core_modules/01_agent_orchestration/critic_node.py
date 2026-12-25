"""Critic 核验与跨库交叉对撞节点（防幻觉、防跨库混算、小样本警示与防死循环）。

核心职责（对应手册 4.5 节）：
1. 漏查重试闸门：检查对应分析模式下的必查 SQL 是否执行；若未执行且 retry_count < 1，
   置 critic_passed=False 回退重查；若已达最大重试次数则放行，严防死循环；
2. 电商小样本警示：当命中商品数 0 < ecom_sample_count < 10 时，注入黄色风险提示；
3. 零结果超前信号：淘宝查出 0 条商品时严禁编造销量，如实注入“超前未传导”提示；
4. 模式 C 确定性四象限对撞：调用 stats_calculator.compute_transmission_quadrants
   按统一设计标签精确 Join 双域统计结果，并生成四象限散点图 ECharts Option。
"""
from typing import Any

from app.agents.state import TrendPulseState
from app.agents.tools.stats_calculator import (
    build_quadrant_echarts,
    compute_transmission_quadrants,
)
from app.config.constants import AnalysisMode, ECOM_MIN_CONFIDENT_SAMPLE_SIZE
from app.infrastructure.logging.logger import logger


def critic_node(state: TrendPulseState) -> dict[str, Any]:
    """执行确定性硬规则核验与模式 C 秀场×电商四象限交叉对撞。"""
    mode = str(state.get("analysis_mode") or AnalysisMode.ECOM_ONLY.value)
    retry_count = int(state.get("retry_count") or 0)
    warnings: list[str] = []

    need_ecom = mode in (AnalysisMode.ECOM_ONLY.value, AnalysisMode.CROSS_ANALYSIS.value)  # 电商数据  模式B、C
    need_runway = mode in (AnalysisMode.RUNWAY_ONLY.value, AnalysisMode.CROSS_ANALYSIS.value)  # runway 数据  模式A、C

    ecom_sqls = state.get("ecom_sql_history") or []
    runway_sql = state.get("runway_sql")       #获取运行过的对应SQL

    # 1. 必查侧 SQL 漏查检核（最多允许回退重试 1 次）
    missing_sides: list[str] = []
    if need_ecom and not ecom_sqls and not (state.get("staged_ecom_products") or []):  #需要电商数据但无历史sql且无实时抓取样本
        missing_sides.append("电商查询")
    if need_runway and not runway_sql:
        missing_sides.append("秀场查询")

    if missing_sides and retry_count < 1:
        msg = f"检测到 {'、'.join(missing_sides)} 未产生有效 SQL，触发自动回退重查（第 {retry_count + 1} 次）"
        logger.warning(f"[CriticNode] {msg}")
        return {
            "critic_passed": False,
            "retry_count": retry_count + 1,
            "warnings": [msg],
        }

    # 2. 电商样本量检验（防小样本误导 & 0 样本严禁编造）
    ecom_cnt = int(state.get("ecom_sample_count") or 0)
    if need_ecom:
        if ecom_cnt == 0:
            warnings.append("淘宝/天猫在售库命中 0 条匹配商品（属超前未传导信号，严禁编造销量）")
        elif ecom_cnt < ECOM_MIN_CONFIDENT_SAMPLE_SIZE:
            warnings.append(
                f"当前细分词淘宝样本仅 {ecom_cnt} 款（<{ECOM_MIN_CONFIDENT_SAMPLE_SIZE} 款），"
                "统计结论仅供参考，建议补充采集"
            )

    # 3. 秀场样本量检验
    runway_cnt = int(state.get("runway_sample_count") or 0)
    if need_runway and runway_cnt == 0:
        warnings.append("秀场造型库当前命中 0 条记录，趋势结论主要参考知识库文献与秀评")

    # 4. 模式 C 专用：Python 确定性对撞四象限矩阵 + 散点图
    quadrant_matrix: list[dict[str, Any]] = []
    ecom_charts = list(state.get("ecom_charts") or [])
    if mode == AnalysisMode.CROSS_ANALYSIS.value:   #模式C
        consensus = state.get("runway_consensus_tags") or []  # 秀场共识标签：标签维度、品牌数量、特征出现次数、品牌排名、是否高置信
        ecom_agg = (state.get("ecom_stats_summary") or {}).get("ecom_tag_agg") or []  # 电商统计结果：子样式、形状特征、商品数、总销量、均价与 CR5
        quadrant_matrix = compute_transmission_quadrants(consensus, ecom_agg)  # 计算并输出四象限矩阵
        if quadrant_matrix:
            ecom_charts.append(build_quadrant_echarts(quadrant_matrix))  # 构建四象限散点图 ECharts Option

    logger.info(
        f"[CriticNode] 核验通过 | mode={mode} ecom_cnt={ecom_cnt} runway_cnt={runway_cnt} "
        f"quadrants={len(quadrant_matrix)} warnings={len(warnings)}"
    )
    return {
        "critic_passed": True,   # 核验通过
        "quadrant_matrix": quadrant_matrix,  # 四象限矩阵
        "ecom_charts": ecom_charts,  # 添加了四象限散点图的电商图表
        "warnings": warnings,  # 警告信息
    }





















