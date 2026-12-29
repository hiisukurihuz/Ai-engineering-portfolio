"""静态 FAQ 问答缓存（Redis + 三道防串单防线 + kb_version 联动失效）。

核心安全设计：
  1. 意图白名单：仅允许 intent == "consult" 且不含订单号正则（ORD\\d+）的静态咨询读写缓存；
  2. 精度闸门：NFKC 归一化 + MIN_CONTAIN_LEN=6 防短词误命中 + 坏答案黑名单过滤；
  3. O(1) 版本失效：Key 嵌入 cs:kb_version，知识库重建时 INCR 版本号瞬间全量淘汰旧缓存。
"""

import hashlib
import json
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Optional

from redis.exceptions import RedisError

from app.config.constants import INTENT_CONSULT
from app.config.settings import settings
from app.infrastructure.logging.logger import logger
from app.infrastructure.redis.client import get_redis_client

KB_VERSION_KEY = "cs:kb_version"
FAQ_KEY_PREFIX = "cs:faq"
FAQ_INDEX_PREFIX = "cs:faq_index"

SIMILARITY_THRESHOLD = 0.85
MIN_CONTAIN_LEN = 6
MAX_INDEX_ENTRIES = 200

_ORDER_NO_RE = re.compile(r"(?<![A-Za-z0-9])ORD\d+(?![A-Za-z0-9])", re.IGNORECASE)
_ERROR_MARKS = (
    "[Error]",
    "处理失败",
    "没有提取到有效答案",
    "服务繁忙",
    "暂不可用",
    "无法判断",
)


def normalize_question(text: str) -> str:
    """对问题做 NFKC 全角折叠、小写化、去标点与压缩空白。"""
    norm = unicodedata.normalize("NFKC", text or "").strip().lower()
    norm = re.sub(r"[^\w\s]", "", norm)
    return re.sub(r"\s+", " ", norm).strip()


def hash_question(norm_text: str) -> str:
    """计算归一化问题的 SHA-256 十六进制摘要（取前 32 位控制 Key 长度）。"""
    return hashlib.sha256(norm_text.encode("utf-8")).hexdigest()[:32]


def is_bad_answer(answer: Optional[str]) -> bool:
    """过滤空回答或包含错误标记的异常答案，禁止污染缓存。"""
    if not answer or not answer.strip():
        return True
    return any(mark in answer for mark in _ERROR_MARKS)


def is_cacheable_query(query: str, intent: str) -> bool:
    """防串单第一道防线：仅静态咨询且不含订单号才允许走 FAQ 缓存。"""
    if intent != INTENT_CONSULT:
        return False
    if _ORDER_NO_RE.search(query or ""):
        return False
    return bool(normalize_question(query))


def _faq_entry_key(kb_version: int, q_hash: str) -> str:
    return f"{FAQ_KEY_PREFIX}:{kb_version}:{q_hash}"


def _faq_index_key(kb_version: int) -> str:
    return f"{FAQ_INDEX_PREFIX}:{kb_version}"


def get_kb_version() -> int:
    """读取当前知识库缓存版本号（Redis 不可用时默认返回 1）。"""
    client = get_redis_client()
    if client is None:
        return 1
    try:
        raw = client.get(KB_VERSION_KEY)
        return max(1, int(raw)) if raw is not None else 1
    except (RedisError, ValueError, TypeError):
        return 1


def bump_kb_version() -> int:
    """知识库重建成功时原子递增 cs:kb_version，O(1) 使旧版本缓存全部失效。"""
    client = get_redis_client()
    if client is None:
        return 1
    try:
        # 若此前尚未初始化该 key（默认视为版本 1），先 SET NX=1 再 INCR 到 2，避免首次递增撞车
        client.set(KB_VERSION_KEY, "1", nx=True)
        ver = int(client.incr(KB_VERSION_KEY))
        logger.info("知识库缓存版本号已递增 | cs:kb_version=%s", ver)
        return ver
    except (RedisError, ValueError, TypeError) as exc:
        logger.warning("递增 cs:kb_version 失败 | err=%s", type(exc).__name__)
        return 1


def _compute_similarity(q_norm: str, query_norm: str) -> float:
    """计算归一化文本相似度（含最短长度包含匹配闸门）。"""
    if (
        len(q_norm) >= MIN_CONTAIN_LEN
        and len(query_norm) >= MIN_CONTAIN_LEN
        and (q_norm in query_norm or query_norm in q_norm)
    ):
        return 1.0
    return SequenceMatcher(None, q_norm, query_norm).ratio()


def get_cached_faq(
    query: str,
    *,
    intent: str = INTENT_CONSULT,
    threshold: float = SIMILARITY_THRESHOLD,
) -> Optional[dict[str, Any]]:
    """查询静态 FAQ 缓存（先 O(1) 精确命中，再受控索引相似匹配；异常静默降级）。"""
    if not is_cacheable_query(query, intent):
        return None

    client = get_redis_client()
    if client is None:
        return None

    query_norm = normalize_question(query)
    q_hash = hash_question(query_norm)

    try:
        kb_ver = get_kb_version()
        exact_raw = client.get(_faq_entry_key(kb_ver, q_hash))
        if exact_raw:
            payload = json.loads(exact_raw)
            if isinstance(payload, dict) and not is_bad_answer(payload.get("answer")):
                return {
                    "answer": payload["answer"],
                    "sources": payload.get("sources") or [],
                    "similarity": 1.0,
                    "kb_version": kb_ver,
                    "saved_tokens": int(payload.get("saved_tokens", 0) or 0),
                }

        index_map = client.hgetall(_faq_index_key(kb_ver))
        if not index_map:
            return None

        best_hash: Optional[str] = None
        best_sim = 0.0
        for cand_hash, cand_norm in index_map.items():
            if not cand_norm:
                continue
            sim = _compute_similarity(cand_norm, query_norm)
            if sim >= threshold and sim > best_sim:
                best_sim = sim
                best_hash = cand_hash

        if not best_hash:
            return None

        sim_raw = client.get(_faq_entry_key(kb_ver, best_hash))
        if not sim_raw:
            return None
        payload = json.loads(sim_raw)
        if not isinstance(payload, dict) or is_bad_answer(payload.get("answer")):
            return None

        return {
            "answer": payload["answer"],
            "sources": payload.get("sources") or [],
            "similarity": round(best_sim, 4),
            "kb_version": kb_ver,
            "saved_tokens": int(payload.get("saved_tokens", 0) or 0),
        }
    except (RedisError, ValueError, TypeError) as exc:
        logger.warning("读取静态 FAQ 缓存失败，降级直走 RAG | err=%s", type(exc).__name__)
        return None


def set_cached_faq(
    query: str,
    answer: str,
    *,
    intent: str = INTENT_CONSULT,
    sources: Optional[list[dict[str, Any]]] = None,
    saved_tokens: int = 0,
    ttl: Optional[int] = None,
) -> bool:
    """写入静态 FAQ 缓存（严格校验意图白名单与坏答案过滤）。"""
    if not is_cacheable_query(query, intent) or is_bad_answer(answer):
        return False

    client = get_redis_client()
    if client is None:
        return False

    query_norm = normalize_question(query)
    q_hash = hash_question(query_norm)
    ttl_seconds = ttl if ttl is not None else settings.FAQ_CACHE_TTL

    try:
        kb_ver = get_kb_version()
        entry_key = _faq_entry_key(kb_ver, q_hash)
        index_key = _faq_index_key(kb_ver)
        payload = json.dumps(
            {
                "question": query_norm,
                "answer": answer,
                "sources": sources or [],
                "saved_tokens": int(saved_tokens or 0),
            },
            ensure_ascii=False,
        )
        index_len = client.hlen(index_key)
        with client.pipeline() as pipe:
            pipe.set(entry_key, payload, ex=ttl_seconds)
            if index_len < MAX_INDEX_ENTRIES or client.hexists(index_key, q_hash):
                pipe.hset(index_key, q_hash, query_norm)
                pipe.expire(index_key, ttl_seconds)
            pipe.execute()
        return True
    except (RedisError, ValueError, TypeError) as exc:
        logger.warning("写入静态 FAQ 缓存失败 | err=%s", type(exc).__name__)
        return False
