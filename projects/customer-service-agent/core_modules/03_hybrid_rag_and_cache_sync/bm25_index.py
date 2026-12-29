"""内存 Jieba + BM25 倒排索引（仅在启动或重建时构建一次，绝不每次请求扫磁盘）。"""

import math
import re
import threading
from typing import Any, Optional

from app.infrastructure.logging.logger import logger
from app.rag.config import RagConfig, get_rag_config
from app.rag.documents import (
    DocumentChunk,
    build_knowledge_fingerprint,
    load_document_chunks,
)
from app.rag.errors import RagDependencyError

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9]+")

_lock = threading.RLock()
_bm25_engine: Optional[Any] = None
_indexed_chunks: list[DocumentChunk] = []
_indexed_fingerprint: str = ""


def tokenize_zh(text: str) -> list[str]:
    """中文检索分词：结合 jieba 搜索引擎模式与字母/数字保留。"""
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return []
    try:
        import jieba
    except ImportError as exc:
        raise RagDependencyError("jieba 未安装，无法构建中文 BM25 索引") from exc

    tokens: list[str] = []
    for raw_tok in jieba.lcut_for_search(cleaned):
        for piece in _TOKEN_RE.findall(raw_tok):
            if piece:
                tokens.append(piece)
    return tokens


def rebuild_bm25_index(chunks: list[DocumentChunk], fingerprint: str) -> int:
    """用已加载片段原子重建内存 BM25 索引，返回入库片段数。"""
    global _bm25_engine, _indexed_chunks, _indexed_fingerprint
    try:
        from rank_bm25 import BM25Okapi
    except ImportError as exc:
        raise RagDependencyError("rank-bm25 未安装，无法构建 BM25 索引") from exc

    with _lock:
        if not chunks:
            _bm25_engine = None
            _indexed_chunks = []
            _indexed_fingerprint = fingerprint
            return 0

        corpus = [tokenize_zh(chunk.text) for chunk in chunks]
        # 确保每篇文档至少有一个 token，防止空语料除零
        corpus = [doc if doc else ["_empty_"] for doc in corpus]
        engine = BM25Okapi(corpus)
        # 采用 Lucene 平滑 IDF，避免极小语料（N <= 2）时 log((N-df+0.5)/(df+0.5)) <= 0 导致全零分
        n_docs = len(corpus)
        doc_freqs: dict[str, int] = {}
        for doc in corpus:
            for word in set(doc):
                doc_freqs[word] = doc_freqs.get(word, 0) + 1
        engine.idf = {
            word: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
            for word, freq in doc_freqs.items()
        }
        _bm25_engine = engine
        _indexed_chunks = list(chunks)
        _indexed_fingerprint = fingerprint
        logger.info("内存 BM25 索引构建完成 | chunks=%s", len(chunks))
        return len(chunks)


def ensure_bm25_ready(config: Optional[RagConfig] = None) -> int:
    """确保当前内存 BM25 索引与磁盘知识指纹一致；未命中时冷建一次。"""
    cfg = config or get_rag_config()
    fp = build_knowledge_fingerprint(cfg)
    with _lock:
        if _bm25_engine is not None and _indexed_fingerprint == fp:
            return len(_indexed_chunks)
        chunks = load_document_chunks(cfg)
        return rebuild_bm25_index(chunks, fp)


def search_bm25(
    query: str,
    *,
    top_k: int = 8,
    config: Optional[RagConfig] = None,
) -> list[tuple[DocumentChunk, float]]:
    """执行内存 BM25 关键词检索，返回按得分降序的 (DocumentChunk, score) 列表。"""
    cfg = config or get_rag_config()
    query_tokens = tokenize_zh(query)
    if not query_tokens:
        return []

    ensure_bm25_ready(cfg)
    with _lock:
        if _bm25_engine is None or not _indexed_chunks:
            return []
        scores = _bm25_engine.get_scores(query_tokens)
        ranked = sorted(
            (
                (chunk, float(score))
                for chunk, score in zip(_indexed_chunks, scores, strict=True)
                if float(score) > 0.0
            ),
            key=lambda item: item[1],
            reverse=True,
        )
        return ranked[:top_k]


def get_bm25_status() -> dict[str, Any]:
    """返回内存 BM25 索引状态摘要。"""
    with _lock:
        return {
            "ready": _bm25_engine is not None,
            "chunk_count": len(_indexed_chunks),
            "fingerprint": _indexed_fingerprint,
        }


def reset_bm25_index() -> None:
    """重置内存 BM25 索引（供测试使用）。"""
    global _bm25_engine, _indexed_chunks, _indexed_fingerprint
    with _lock:
        _bm25_engine = None
        _indexed_chunks = []
        _indexed_fingerprint = ""
