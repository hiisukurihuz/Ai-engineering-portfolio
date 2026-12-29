"""产品与规则咨询节点（兼容同步兜底 + 真流式 LLM 输出与 Token 观测）。"""

from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool

from app.agents.domain_rules import match_local_kb
from app.agents.nodes.types import NodeResult
from app.infrastructure.llm.factory import get_text_llm
from app.infrastructure.llm.prompt_loader import load_prompt
from app.infrastructure.llm.usage_tracker import UsageTracker
from app.infrastructure.logging.logger import logger
from app.infrastructure.safety.content_safety import filter_sensitive_words
from app.rag.hybrid_retriever import retrieve_hybrid

FALLBACK_HUMAN_REPLY = (
    "抱歉，暂无相关解决方案，已为您转人工客服，稍后会有工作人员与您联系。"
)


def rag_query(message: str) -> Any:
    """同进程中文混合检索入口（Vector + Jieba BM25 + RRF）。"""
    return retrieve_hybrid(message)


def retrieve_consult_context(
    message: str,
) -> tuple[Optional[str], list[dict[str, Any]], bool]:
    """检索咨询上下文，返回 (上下文或直接回答文本, 来源列表, 是否可直接作为最终回复)。"""
    try:
        raw = rag_query(message)
        if isinstance(raw, tuple):
            context_text, sources = raw
            if context_text:
                return str(context_text), list(sources or []), False
        elif isinstance(raw, str) and raw.strip():
            return raw, [{"source": "知识库检索", "score": 1.0}], False
    except Exception as exc:
        logger.warning("RAG 检索失败，降级本地知识库 | err=%s", type(exc).__name__)

    local_answer = match_local_kb(message)
    if local_answer:
        return local_answer, [{"source": "内置售后FAQ", "score": 1.0}], True

    return None, [], False


def execute_consult(message: Optional[str]) -> NodeResult:
    """同步产品咨询入口（保持与 Step 2 用例完全兼容）。"""
    cleaned = (message or "").strip()
    if not cleaned:
        return NodeResult(reply_text=FALLBACK_HUMAN_REPLY)

    context_text, sources, _ = retrieve_consult_context(cleaned)
    if context_text:
        return NodeResult(reply_text=context_text, sources=sources)
    return NodeResult(reply_text=FALLBACK_HUMAN_REPLY)


def _build_consult_messages(
    question: str,
    context_text: str,
    chat_history: Optional[list[dict[str, str]]],
) -> list[Any]:
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    system_prompt = load_prompt("rag_answer_v1")
    messages: list[Any] = [
        SystemMessage(content=f"{system_prompt}\n\n知识库内容：\n{context_text}")
    ]
    for turn in (chat_history or [])[-6:]:
        role = turn.get("role")
        content = (turn.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "assistant":
            messages.append(AIMessage(content=content))
    messages.append(HumanMessage(content=f"用户问题：{question}\n请给出回答："))
    return messages


def _extract_chunk_delta(chunk: Any) -> str:
    content = getattr(chunk, "content", "")
    if isinstance(content, list):
        return "".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item)
            for item in content
        )
    return str(content or "")


async def astream_consult(
    message: Optional[str],
    *,
    chat_history: Optional[list[dict[str, str]]] = None,
    emit_chunk: Optional[Callable[[str, list[dict[str, Any]]], None]] = None,
) -> tuple[NodeResult, bool]:
    """执行咨询真流式生成（逐 Token 下发），返回 (NodeResult, 是否已真流式推送)。"""
    cleaned = (message or "").strip()
    if not cleaned:
        return NodeResult(reply_text=FALLBACK_HUMAN_REPLY), False

    context_text, sources, _ = await run_in_threadpool(retrieve_consult_context, cleaned)
    if not context_text:
        return NodeResult(reply_text=FALLBACK_HUMAN_REPLY), False

    llm = await run_in_threadpool(lambda: get_text_llm(streaming=True))
    if llm is None:
        return NodeResult(reply_text=context_text, sources=sources), False

    messages = _build_consult_messages(cleaned, context_text, chat_history)
    parts: list[str] = []
    tracker = UsageTracker()
    usage_captured = False

    try:
        async for chunk in llm.astream(messages):
            delta = _extract_chunk_delta(chunk)
            if delta:
                safe_delta = filter_sensitive_words(delta)
                parts.append(safe_delta)
                if emit_chunk is not None:
                    emit_chunk(safe_delta, sources)

            # 仅从带 usage 载荷的尾部 chunk 读取累计 Token，并保证单次请求 llm_calls=1
            has_usage = bool(getattr(chunk, "usage_metadata", None)) or bool(
                (getattr(chunk, "response_metadata", None) or {}).get("token_usage")
            )
            if has_usage:
                temp = UsageTracker()
                temp.record_message(chunk)
                tracker = temp
                usage_captured = True

        full_text = "".join(parts).strip()
        if not full_text:
            return NodeResult(reply_text=context_text, sources=sources), False
        if not usage_captured:
            tracker.llm_calls = 1
        return (
            NodeResult(
                reply_text=full_text,
                sources=sources,
                usage=tracker.to_dict(),
            ),
            True,
        )
    except Exception as exc:
        logger.warning("咨询流式 LLM 调用失败，降级返回检索原文 | err=%s", type(exc).__name__)
        return NodeResult(reply_text=context_text, sources=sources), False
