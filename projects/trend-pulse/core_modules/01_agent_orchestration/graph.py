"""LangGraph 显式状态机编排与编译（取代黑盒 Agent-as-Tool 嵌套）。

状态流转拓扑：
    START -> planner
      ├─ runway_only    -> runway_worker ──────────────┐
      ├─ ecom_only      -> ecom_worker ────────────────┼─> critic
      └─ cross_analysis -> [ecom_worker, runway_worker]┘
    critic
      ├─ critic_passed=False (retry_count < 1) -> planner
      └─ critic_passed=True                    -> reporter -> END
"""

from typing import Any, Literal

from langgraph.graph import END, START, StateGraph

from app.agents.nodes.critic_node import critic_node
from app.agents.nodes.ecom_worker_node import ecom_worker_node
from app.agents.nodes.planner_node import planner_node
from app.agents.nodes.reporter_node import reporter_node
from app.agents.nodes.runway_worker_node import runway_worker_node
from app.agents.state import TrendPulseState
from app.config.constants import AnalysisMode


def router_after_planner(state: TrendPulseState)-> list[str]:
    """根据 Planner 判定的分析模式，决定单路调度或 Mode C 双 Worker 并行分发。"""
    # 日常泛问频率高，用作兜底；同时与planner.node中的默认值保持一致
    mode=str(state.get("analysis_mode") or AnalysisMode.ECOM_ONLY.value)
    if mode == AnalysisMode.RUNWAY_ONLY.value:   #只走秀场
        return ["runway_worker"]
    if mode == AnalysisMode.ECOM_ONLY.value:     #只走电商
        return ["ecom_worker"]
    return ["ecom_worker", "runway_worker"]      # 走双路


def route_after_critic(state: TrendPulseState)-> Literal["reporter", "planner"]:
    """Critic 核验通过进入 Reporter 撰稿；必查 SQL 漏查时回退 Planner 重试（最多 1 次）。"""
    return "reporter" if state.get("critic_passed") else "planner"  #核心节点验证通过则进入 Reporter


def build_trend_pulse_graph(
    *,
    planner: Any = None,
    ecom_worker: Any = None,
    runway_worker: Any = None,
    critic: Any = None,
    reporter: Any = None,
) -> Any:
    """构建并编译 TrendPulse 状态机图（支持依赖注入节点用于离线流转单测）。"""
    graph=StateGraph(TrendPulseState)

    graph.add_node("planner", planner or planner_node)
    graph.add_node("ecom_worker", ecom_worker or ecom_worker_node)
    graph.add_node("runway_worker", runway_worker or runway_worker_node)
    graph.add_node("critic", critic or critic_node)
    graph.add_node("reporter", reporter or reporter_node)

    graph.add_edge(START, "planner")
    graph.add_conditional_edges(
        "planner",
        router_after_planner,
        ["ecom_worker", "runway_worker"]
    )
    graph.add_edge("ecom_worker", "critic")
    graph.add_edge("runway_worker", "critic")
    graph.add_conditional_edges(
        "critic",
        route_after_critic,
        {"reporter": "reporter", "planner": "planner"}
    )
    graph.add_edge("reporter",END)

    return graph.compile()

trend_pulse_graph = build_trend_pulse_graph()



















































