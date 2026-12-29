"""售后领域纯规则函数（零外部 IO，方便单测与确定性规则护栏复用）。"""

import random
import re
from datetime import datetime
from typing import Any, Optional

from app.config.constants import (
    AFTERSALE_NO_PREFIX_MAP,
    COMPLAINT_TYPES,
    INTENT_CN_MAP,
    INTENT_KEYWORDS,
    INTENT_OTHER,
    LOCAL_KB,
    QUALITY_KEYWORDS,
)
from app.infrastructure.database.session import utcnow

# 负向环视边界：修复原 \b 在中文紧贴英文订单号（如 "订单是ORD123"）时提取失败的问题
_ORDER_NO_RE = re.compile(r"(?<![A-Za-z0-9])(ORD\d+)(?![A-Za-z0-9])", re.IGNORECASE)


def gen_aftersale_no(aftersale_type: str) -> str:
    """生成售后单号：前缀（RF/EX/CP/AS）+ 14 位时间戳 + 3 位随机数。"""
    prefix = AFTERSALE_NO_PREFIX_MAP.get(aftersale_type, "AS")
    ts = utcnow().strftime("%Y%m%d%H%M%S")
    return f"{prefix}{ts}{random.randint(100, 999)}"


def intent_to_cn(intent: str) -> str:
    """意图标签转为标准中文展示名。"""
    return INTENT_CN_MAP.get(intent, "售后")


def extract_order_no(text: Optional[str]) -> str:
    """从文本中提取 ORD 开头的订单号，未匹配返回空串。"""
    match = _ORDER_NO_RE.search(text or "")
    return match.group(1) if match else ""


def extract_reason(message: Optional[str]) -> str:
    """从用户消息中清洗礼貌词、意图词与标点，保留核心问题描述。"""
    if not message:
        return ""
    cleaned = message
    cleaned = re.sub(r"(我要|申请|想|要|麻烦|请|帮我|帮我办理|办理)", "", cleaned)
    cleaned = re.sub(
        r"(退款|退货|换货|换一个|退掉|退回|退钱|退了|退款申请|换货申请)",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"\b(refund|exchange|complaint|consult)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"(一下|的话|吧|呢|啊|哦|嗯|了)$", "", cleaned)
    return cleaned.strip(" \t\r\n，,。.、;；:：!！?？")


def is_quality_issue(text: Optional[str]) -> bool:
    """判断用户描述是否命中质量问题关键词表。"""
    content = text or ""
    return any(keyword in content for keyword in QUALITY_KEYWORDS)


def days_since_sign(order: Any) -> Optional[int]:
    """计算签收至今天数；未签收返回 None，签收当天返回 0。"""
    sign_time = getattr(order, "sign_time", None)
    if not sign_time:
        return None
    if sign_time.tzinfo is None:
        now = utcnow()
    else:
        now = datetime.now(sign_time.tzinfo)
    return (now - sign_time).days


def detect_intent_by_keywords(text: Optional[str]) -> str:
    """LLM 不可用时的关键词兜底意图识别（投诉 > 换货 > 退款）。"""
    lowered = (text or "").lower()
    for intent, keywords in INTENT_KEYWORDS.items():
        if any(kw in lowered for kw in keywords):
            return intent
    return INTENT_OTHER


def detect_complaint_type_by_keywords(message: Optional[str]) -> str:
    """投诉类型关键词兜底识别：商品质量 / 物流时效 / 服务态度 / 其他。"""
    content = message or ""
    for ctype, keywords in COMPLAINT_TYPES.items():
        if any(kw in content for kw in keywords):
            return ctype
    return "其他"


def build_missing_prompt(missing: list[str], intent: str) -> str:
    """根据缺失槽位与意图生成通用追问话术（不再写死退款）。"""
    cn_name = intent_to_cn(intent)
    if "order_no" in missing and "reason" in missing:
        return f"好的，您需要{cn_name}。请提供订单号和具体原因。"
    if "order_no" in missing:
        return f"好的，您需要{cn_name}。请提供您的订单号（例如 ORD202609050004）。"
    if "reason" in missing:
        return (
            f"订单已确认。请补充说明您需要{cn_name}的具体原因"
            "（例如：商品存在质量问题、破损等）。"
        )
    return "请继续描述您的需求。"


def match_local_kb(message: Optional[str]) -> Optional[str]:
    """本地内置知识库兜底匹配（按长度 >= 2 的中文/英文关键词命中）。"""
    lowered = (message or "").lower()
    if not lowered:
        return None
    for item in LOCAL_KB:
        q_words = re.findall(r"[\u4e00-\u9fa5a-z]+", item["q"].lower())
        if any(word in lowered for word in q_words if len(word) >= 2):
            return item["a"]
    return None
