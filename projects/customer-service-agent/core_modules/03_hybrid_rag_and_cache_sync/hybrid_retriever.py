"""同进程中文混合检索器（Vector + Jieba BM25 + RRF 重排）。"""

from dataclasses import dataclass
from typing import Any, Optional

from app.infrastructure.logging.logger import logger
from app.rag.bm25_index import search_bm25
from app.rag.config import RagConfig, get_rag_config
from app.rag.embeddings import embed_query
from app.rag.ingest import get_chroma_client, get_collection, is_knowledge_base_ready


@dataclass
class _Candidate:
    chunk_id: str
    text: str
    source: str
    vec_rank: Optional[int] = None
    vec_score: float = 0.0
    bm25_rank: Optional[int] = None
    bm25_score: float = 0.0
    rrf_score: float = 0.0


def _query_vector_candidates(
    text: str,
    cfg: RagConfig,
    candidate_k: int,
) -> list[tuple[str, str, str, float]]:
    if not is_knowledge_base_ready(cfg):
        return []
    try:
        client = get_chroma_client(str(cfg.persist_dir))
        collection = get_collection(client, cfg.collection_name)
        total = int(collection.count())
        if total == 0:
            return []
        vector = embed_query(text, cfg)
        result = collection.query(
            query_embeddings=[vector],
            n_results=min(candidate_k, total),
            include=["documents", "metadatas", "distances"],
        )
    except Exception as exc:
        logger.warning("Chroma 向量检索失败 | err=%s", type(exc).__name__)
        return []

    ids = (result.get("ids") or [[]])[0]
    docs = (result.get("documents") or [[]])[0]
    metas = (result.get("metadatas") or [[]])[0]
    dists = (result.get("distances") or [[]])[0]

    hits: list[tuple[str, str, str, float]] = []
    for cid, doc, meta, dist in zip(ids, docs, metas, dists, strict=False):
        try:
            score = 1.0 - float(dist)
        except (TypeError, ValueError):
            score = 0.0
        if score < cfg.score_threshold:
            continue
        source = str((meta or {}).get("source", "knowledge"))
        hits.append((str(cid), str(doc), source, score))
    hits.sort(key=lambda item: item[3], reverse=True)
    return hits


def retrieve_vector_only(
    message: str,
    *,
    top_k: Optional[int] = None,
    config: Optional[RagConfig] = None,
) -> tuple[Optional[str], list[dict[str, Any]]]:
    """纯单路向量检索（主要用于基线对比评测）。"""
    text = (message or "").strip()
    if not text:
        return None, []
    cfg = config or get_rag_config()
    final_k = int(top_k or cfg.top_k)
    hits = _query_vector_candidates(text, cfg, final_k)[:final_k]
    if not hits:
        return None, []
    context = "\n\n".join(f"【知识来源：{src}】\n{doc}" for _, doc, src, _ in hits)
    sources = [{"source": src, "score": round(score, 4)} for _, _, src, score in hits]
    return context, sources


def retrieve_hybrid(
    message: str,
    *,
    top_k: Optional[int] = None,
    config: Optional[RagConfig] = None,
) -> tuple[Optional[str], list[dict[str, Any]]]:
    """执行 Vector + Jieba BM25 双路召回并按 RRF 重排，返回 (上下文, 来源列表)。"""
    text = (message or "").strip()
    if not text:
        return None, []

    cfg = config or get_rag_config()
    final_k = int(top_k or cfg.top_k)
    candidate_k = max(final_k * 2, 8)

    vec_hits = _query_vector_candidates(text, cfg, candidate_k)
    try:
        bm25_hits = search_bm25(text, top_k=candidate_k, config=cfg)
    except Exception as exc:
        logger.warning("BM25 检索失败，退化为单路向量 | err=%s", type(exc).__name__)
        bm25_hits = []

    pool: dict[str, _Candidate] = {}
    for rank, (cid, doc, source, score) in enumerate(vec_hits, start=1):
        pool[cid] = _Candidate(
            chunk_id=cid,
            text=doc,
            source=source,
            vec_rank=rank,
            vec_score=score,
        )

    for rank, (chunk, b_score) in enumerate(bm25_hits, start=1):
        if chunk.chunk_id in pool:
            cand = pool[chunk.chunk_id]
            cand.bm25_rank = rank
            cand.bm25_score = b_score
        elif b_score >= cfg.min_bm25_score:
            pool[chunk.chunk_id] = _Candidate(
                chunk_id=chunk.chunk_id,
                text=chunk.text,
                source=str(chunk.metadata.get("source", "knowledge")),
                bm25_rank=rank,
                bm25_score=b_score,
            )

    if not pool:
        logger.debug("混合检索无命中片段 | query=%s", text[:40])
        return None, []

    rrf_k = max(1, int(cfg.rrf_k))
    max_possible_rrf = 2.0 / (rrf_k + 1)
    for cand in pool.values():
        score = 0.0
        if cand.vec_rank is not None:
            score += 1.0 / (rrf_k + cand.vec_rank)
        if cand.bm25_rank is not None:
            score += 1.0 / (rrf_k + cand.bm25_rank)
        cand.rrf_score = score

    ranked = sorted(
        pool.values(),
        key=lambda c: (c.rrf_score, c.vec_score, c.bm25_score),
        reverse=True,
    )[:final_k]

    context = "\n\n".join(f"【知识来源：{c.source}】\n{c.text}" for c in ranked)
    sources = [
        {
            "source": c.source,
            "score": round(min(1.0, c.rrf_score / max_possible_rrf), 4),
            "vec_score": round(c.vec_score, 4),
            "bm25_score": round(c.bm25_score, 4),
        }
        for c in ranked
    ]
    logger.debug(
        "混合检索完成 | query=%s | vec=%s | bm25=%s | fused=%s",
        text[:30],
        len(vec_hits),
        len(bm25_hits),
        len(ranked),
    )
    return context, sources
