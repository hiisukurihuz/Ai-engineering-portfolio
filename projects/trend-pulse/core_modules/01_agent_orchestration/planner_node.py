"""Planner 意图路由与子查询拆解节点。

根据用户提问，识别三类标准分析模式（runway_only / ecom_only / cross_analysis），
提取一级品类与目标秀场季度，并拆解出电商统计子问题与秀场趋势子问题。
"""

from collections.abc import Awaitable, Callable
import re
from typing import Any

from app.agents.state import TrendPulseState
from app.config.constants import AnalysisMode, CategoryRoot, TaskIntent
from app.infrastructure.llm.llm_factory import LlmClientError, TextLlmClient, get_main_llm
from app.infrastructure.llm.prompt_loader import load_prompt
from app.infrastructure.logging.logger import logger
from app.tagging.vision_client import VisionParseError, extract_json_dict

_RUNWAY_HINTS = ("秀场", "大牌", "时装周", "奢牌", "vogue", "趋势报告", "wgsn", "早春", "春夏", "秋冬")
_ECOM_HINTS = ("淘宝", "天猫", "销量", "价格带", "蓝海", "红海", "差评", "断码", "b店", "c店", "跟款", "打版", "痛点", "产品")
_SHOE_HINTS = ("鞋", "玛丽珍", "乐福", "德训", "芭蕾", "高跟", "单鞋", "凉拖", "短靴", "穆勒")
_CLOTHING_HINTS = ("连衣裙", "西装", "衬衫", "半裙", "风衣", "开衫", "女装", "阔腿裤", "外套", "吊带")
_FOLLOWUP_PRONOUNS = ("这些", "它们", "那几款", "那些", "上面", "刚才", "上轮", "上述", "这批")
_LIVE_CRAWL_HINTS = ("实时", "最新", "现爬", "现搜", "帮我搜", "搜一下", "查一下淘宝", "当前市场")
_QUICK_LOOKUP_HINTS = ("销量最高", "卖得最好", "同类", "同款", "如图", "找几款", "看看现在", "多少钱")
_PRODUCT_NOUN_HINTS = (
    "玛丽珍", "乐福", "德训", "芭蕾", "高跟", "单鞋", "凉拖", "短靴", "穆勒", "老爹鞋",
    "连衣裙", "西装", "衬衫", "半裙", "风衣", "开衫", "阔腿裤", "外套", "吊带", "鞋", "裙",
)
_VALID_CRAWL_SORTS = {"sales", "lowest_price", "highest_price", "relevance"}


def sanitize_taobao_keyword(raw_kw: str, category_root: str | None = None) -> str:
    """将搜词精简为最多 1～2 个高召回核心词，防止多属性堆叠导致淘宝返回 0 结果。"""
    cleaned = re.sub(r"[，,。、/|；;]+", " ", (raw_kw or "").strip())
    parts = [p.strip() for p in cleaned.split() if p.strip()]
    if len(parts) >= 2:
        noun_tokens = [p for p in parts if any(n in p for n in _PRODUCT_NOUN_HINTS)]
        other_tokens = [p for p in parts if p not in noun_tokens]
        selected: list[str] = []
        if noun_tokens:
            if other_tokens:
                selected.append(other_tokens[0])
            selected.append(noun_tokens[0])
        else:
            selected = parts[:2]
        return " ".join(selected)[:16]
    if len(parts) == 1:
        return parts[0][:12]
    return "连衣裙" if category_root == CategoryRoot.WOMEN_CLOTHING.value else "玛丽珍单鞋"


def _infer_crawl_keyword(text: str, category_filter: str | None) -> str:
    """从自然语言问题中提炼 1～2 个适合淘宝搜索的核心词。"""
    nouns = [
        k for k in (*_SHOE_HINTS, *_CLOTHING_HINTS)
        if k in text and k not in {"鞋", "女装"}
    ]
    modifiers = [
        k for k in ("方头", "尖头", "粗跟", "平底", "翻毛皮", "漆皮", "法式", "复古")
        if k in text
    ]
    if nouns:
        raw = f"{modifiers[0]} {nouns[0]}" if modifiers else nouns[0]
        return sanitize_taobao_keyword(raw, category_filter)
    if modifiers:
        suffix = "女装" if category_filter == CategoryRoot.WOMEN_CLOTHING.value else "女鞋"
        return sanitize_taobao_keyword(f"{modifiers[0]} {suffix}", category_filter)
    return "连衣裙" if category_filter == CategoryRoot.WOMEN_CLOTHING.value else "玛丽珍单鞋女"


def _format_conversation_history(history: list[dict[str, str]] | None) -> str:
    """将最近几轮对话浓缩为 Planner 可读的多轮上下文文本。"""
    if not history:
        return "无"
    lines: list[str] = []
    for idx, turn in enumerate(history[-3:], start=1):
        uq = str(turn.get("user_query") or "").strip()
        summary = str(turn.get("assistant_summary") or "").strip().replace("\n", " ")[:180]
        if uq:
            lines.append(f"第{idx}轮 用户问：{uq} | 上轮结论摘要：{summary or '无'}")
    return "\n".join(lines) if lines else "无"


def _rule_based_plan(
    query: str,
    category_filter: str | None,
    history: list[dict[str, str]] | None = None,
    allow_live_crawl: bool = False,
) -> dict[str, Any]:
    """当主力 LLM 未配置或输出异常时的确定性规则路由兜底（支持多轮指代补全）。"""
    last_user_q = str((history or [])[-1].get("user_query") or "").strip() if history else ""
    is_followup = bool(last_user_q and any(p in query for p in _FOLLOWUP_PRONOUNS))
    effective_query = f"{last_user_q}；追问：{query}" if is_followup else query

    q_low = effective_query.lower()
    has_runway = any(k in q_low for k in _RUNWAY_HINTS)
    has_ecom = any(k in q_low for k in _ECOM_HINTS)

    if has_runway and has_ecom:
        mode = AnalysisMode.CROSS_ANALYSIS
    elif has_runway:
        mode = AnalysisMode.RUNWAY_ONLY
    else:
        mode = AnalysisMode.ECOM_ONLY

    cat = category_filter
    if not cat:
        if any(k in q_low for k in _SHOE_HINTS):
            cat = CategoryRoot.WOMEN_SHOES.value
        elif any(k in q_low for k in _CLOTHING_HINTS):
            cat = CategoryRoot.WOMEN_CLOTHING.value

    is_quick_lookup = mode == AnalysisMode.ECOM_ONLY and any(k in q_low for k in _QUICK_LOOKUP_HINTS)
    if mode == AnalysisMode.RUNWAY_ONLY:
        task_intent = TaskIntent.TREND_DESIGN.value
    elif is_quick_lookup:
        task_intent = TaskIntent.QUICK_LOOKUP.value
    else:
        task_intent = TaskIntent.MARKET_ANALYSIS.value

    # 构建确定性规则路由结果，下游节点可直接使用
    has_live_intent = any(k in q_low for k in _LIVE_CRAWL_HINTS) or (
        allow_live_crawl and any(k in q_low for k in ("现在", *_QUICK_LOOKUP_HINTS))
    )
    need_live = mode != AnalysisMode.RUNWAY_ONLY and has_live_intent
    crawl_params = (
        {
            "keyword": _infer_crawl_keyword(effective_query, cat),
            "category_root": cat or CategoryRoot.WOMEN_SHOES.value,
            "sort_by": "lowest_price" if "便宜" in q_low or "低价" in q_low else "sales",
        }
        if mode != AnalysisMode.RUNWAY_ONLY
        else None
    )
    return {
        "analysis_mode": mode.value,
        "task_intent": task_intent,
        "category_filter": cat,
        "target_season": "2027SS_RTW",
        "ecom_sub_question": effective_query if mode in (AnalysisMode.ECOM_ONLY, AnalysisMode.CROSS_ANALYSIS) else None,
        "runway_sub_question": effective_query if mode in (AnalysisMode.RUNWAY_ONLY, AnalysisMode.CROSS_ANALYSIS) else None,
        "need_live_crawl": need_live,
        "live_crawl_params": crawl_params,
    }


def create_planner_node(
    llm_client: TextLlmClient | None = None,
) -> Callable[[TrendPulseState], Awaitable[dict[str, Any]]]:
    """构建 Planner 异步节点函数（支持依赖注入离线 Mock LLM）。"""
    client = llm_client or get_main_llm()

    async def planner_node(state: TrendPulseState) -> dict[str, Any]:
        query = state.get("user_query", "").strip()
        cat_filter = state.get("category_filter")
        uploaded_img = state.get("uploaded_image_url") or "无"
        history = state.get("conversation_history") or []
        allow_live = bool(state.get("allow_live_crawl"))

        plan = _rule_based_plan(
            query,
            cat_filter,
            history=history,
            allow_live_crawl=allow_live,
        )
        token_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

        if client.is_configured and query:  # LLM 配置有效且有用户提问，覆盖确定性规则路由plan
            try:
                system_prompt = load_prompt(
                    "planner_v1",
                    uploaded_image_url=uploaded_img,
                    allow_live_crawl=str(allow_live).lower(),
                    conversation_history=_format_conversation_history(history),
                )
                resp = await client.acomplete(
                    system_prompt=system_prompt,
                    user_prompt=f"用户提问：{query}",
                    temperature=0.0,
                )
                token_usage = {
                    "input_tokens": resp.input_tokens,
                    "output_tokens": resp.output_tokens,
                    "total_tokens": resp.total_tokens,
                }
                parsed = extract_json_dict(resp.content)
                raw_mode = str(parsed.get("analysis_mode") or "").strip()  #识别分析模式
                #路由
                if raw_mode in {m.value for m in AnalysisMode}:  #三类标准路由模式
                    plan["analysis_mode"] = raw_mode
                raw_intent = str(parsed.get("task_intent") or "").strip()
                if raw_intent in {t.value for t in TaskIntent}:
                    plan["task_intent"] = raw_intent
                if parsed.get("category_filter") in {c.value for c in CategoryRoot}:  #一级品类过滤
                    plan["category_filter"] = parsed["category_filter"]
                if parsed.get("target_season"):  #目标季过滤
                    plan["target_season"] = str(parsed["target_season"])
                plan["ecom_sub_question"] = parsed.get("ecom_sub_question") or plan["ecom_sub_question"]  #电商子问题
                plan["runway_sub_question"] = parsed.get("runway_sub_question") or plan["runway_sub_question"]  #秀场子问题
                if isinstance(parsed.get("need_live_crawl"), bool):
                    plan["need_live_crawl"] = parsed["need_live_crawl"] if allow_live else False
                raw_cp = parsed.get("crawl_params")
                if isinstance(raw_cp, dict) and str(raw_cp.get("keyword") or "").strip():
                    cp_cat = raw_cp.get("category_root")
                    resolved_cat = (
                        cp_cat
                        if cp_cat in {c.value for c in CategoryRoot}
                        else (plan["category_filter"] or CategoryRoot.WOMEN_SHOES.value)
                    )
                    cp_sort = str(raw_cp.get("sort_by") or "sales")
                    plan["live_crawl_params"] = {
                        "keyword": sanitize_taobao_keyword(str(raw_cp["keyword"]), resolved_cat),
                        "category_root": resolved_cat,
                        "sort_by": cp_sort if cp_sort in _VALID_CRAWL_SORTS else "sales",
                    }
            except (LlmClientError, VisionParseError) as exc:
                logger.warning(f"[PlannerNode] LLM 路由解析失败，降级规则路由: {exc}")

        # 严格对齐各模式下的子查询字段，防止无用分支残留
        mode = plan["analysis_mode"]
        if mode == AnalysisMode.RUNWAY_ONLY.value:  # 仅秀场模式
            plan["ecom_sub_question"] = None
            plan["runway_sub_question"] = plan["runway_sub_question"] or query
            plan["need_live_crawl"] = False
            plan["live_crawl_params"] = None
        elif mode == AnalysisMode.ECOM_ONLY.value:  # 仅电商模式
            plan["runway_sub_question"] = None
            plan["ecom_sub_question"] = plan["ecom_sub_question"] or query
        else:  # 跨模式
            plan["ecom_sub_question"] = plan["ecom_sub_question"] or query
            plan["runway_sub_question"] = plan["runway_sub_question"] or query

        logger.info(
            f"[PlannerNode] 路由判定完成 | mode={mode} intent={plan.get('task_intent')} "
            f"category={plan['category_filter']} season={plan['target_season']} "
            f"need_live_crawl={plan.get('need_live_crawl')}"
        )
        return {
            **plan,
            "token_usage": token_usage,
        }

    return planner_node


planner_node = create_planner_node()
