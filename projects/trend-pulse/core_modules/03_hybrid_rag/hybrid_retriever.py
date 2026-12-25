"""时尚词表增强的双路混合检索器（ChromaDB 向量 Top-10 + Jieba BM25 Top-10 + RRF 重排）。

功能（对应技术手册 4.4 节）：
1. 动态把 design_tag_taxonomy 中的时尚专有词（如“安可拉红”“德训鞋”“翻毛皮麂皮”）注入 jieba 词典，
   防止中文分词把核心行业术语切碎导致 BM25 召回失效；
2. 向量检索擅长语义泛化，BM25 擅长精准匹配潘通色号/品牌名/细分鞋型；
3. 通过确定性 RRF（Reciprocal Rank Fusion）融合双路排序，返回带精确页码角标的引用片段。

架构取舍：
私域趋势报告切片量在几千条级别，只存 ChromaDB 一份数据源就能同时跑向量 + BM25，既不用额外部署 Elasticsearch，又保证两路数据 100% 同步
即：ChromaDB内同时存储：embeddings 嵌入向量 ,documents 文本内容 ,metadatas 元数据
"""

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import jieba
from rank_bm25 import BM25Okapi

from app.infrastructure.database.chroma_client import (
    TREND_KNOWLEDGE_COLLECTION,
    get_chroma_client,
)
from app.infrastructure.logging.logger import logger

_DEFAULT_FASHION_TERMS = [
    "安可拉红",
    "翻毛皮",
    "翻毛皮麂皮",
    "德训鞋",
    "玛丽珍",
    "勃肯鞋",
    "乐福鞋",
    "芭蕾平底",
    "老爹鞋",
    "穆勒鞋",
    "茶歇连衣裙",
    "小香风外套",
    "粗花呢",
    "醋酸真丝",
    "微方头",
    "粗中跟",
    "厚底松糕",
]


@dataclass
class RetrievedChunk:
    """混合检索命中的单条知识片段（附带可读引用角标）。"""

    chunk_id: str
    text: str
    metadata: dict[str, Any]
    score: float
    citation_label: str


def register_fashion_dictionary(terms: list[str] | None = None) -> int:
    """将标准时尚术语注入 Jieba 分词词典，防止专有名词被切碎。"""
    all_terms = list(dict.fromkeys([*_DEFAULT_FASHION_TERMS, *(terms or [])]))
    for term in all_terms:
        cleaned = term.strip()
        if len(cleaned) >= 2:  # 过滤单字词
            jieba.add_word(cleaned, freq=10000)
    return len(all_terms)


def tokenize_fashion_text(text: str) -> list[str]:
    """使用时尚词表增强后的 Jieba 执行中文分词并过滤纯空白符号。"""
    return [tok.strip().lower() for tok in jieba.lcut(text) if tok.strip()]


def rrf_fuse(
    vector_ids: list[str],
    bm25_ids: list[str],
    *,
    k: int = 60,   # 倒数排名融合参数 论文实证的平滑常数，防止第 1 名和第 2 名分差过于悬殊
) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion（倒数排名融合）：对两路有序 ID 列表融合打分并降序返回。"""
    scores: dict[str, float] = defaultdict(float)
    for rank, doc_id in enumerate(vector_ids, start=1):  # 向量检索
        scores[doc_id] += 1.0 / (k + rank)     # 向量检索打分
    for rank, doc_id in enumerate(bm25_ids, start=1):  # BM25 检索
        scores[doc_id] += 1.0 / (k + rank)     # BM25 检索打分
    # 为排除不同路检索结果分值影响，采用统计的排名计分方式： 双路都命中的总分之和  总> 单路命中的总分
    return sorted(scores.items(), key=lambda x: x[1], reverse=True)  # 排名总分降序


def _format_citation_label(metadata: dict[str, Any]) -> str:
    """将 Chunk 元数据格式化为报告标准角标（如 `[2027春夏趋势.pdf P.12]`）。"""
    title = str(metadata.get("doc_title") or "趋势知识库")
    source_type = metadata.get("source_type")
    page_no = metadata.get("page_no")
    if source_type == "private_pdf" and page_no:
        return f"[{title} P.{page_no}]"
    return f"[{title}]"


class HybridRetriever:
    """ChromaDB 向量 + Jieba BM25 双路混合检索器。"""

    def __init__(
        self,
        collection: Any | None = None,
        collection_name: str = TREND_KNOWLEDGE_COLLECTION,
        fashion_terms: list[str] | None = None,
    ) -> None:
        self._collection = collection
        self._collection_name = collection_name
        register_fashion_dictionary(fashion_terms)

    def _get_collection(self) -> Any:
        """获取 Chroma 集合"""
        if self._collection is not None:
            return self._collection
        return get_chroma_client().get_or_create_collection(self._collection_name)  # 获取存为trend_knowledge的Chroma数据

    def _build_where(
        self,
        season: str | None = None,
        category: str | None = None,
        source_type: str | None = None,
    ) -> dict[str, Any] | None:
        """根据前端选择进行元数据预过滤"""
        clauses: list[dict[str, Any]] = []
        if season:
            clauses.append({"season": season})
        if category and category != "all":
            clauses.append({"category": {"$in": [category, "all"]}}) # 查女鞋时不能把综合报告滤掉，因此加上all
        if source_type:
            clauses.append({"source_type": source_type})
        if not clauses:
            return None
        return clauses[0] if len(clauses) == 1 else {"$and": clauses}

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        recall_k: int = 10,
        season: str | None = None,
        category: str | None = None,
        source_type: str | None = None,
    ) -> list[RetrievedChunk]:
        """执行向量 Top-N + BM25 Top-N 双路召回并经 RRF 重排返回 Top-K。"""
        if not query or not query.strip():
            return []

        col = self._get_collection()  # 获取 Chroma 集合
        where = self._build_where(season=season, category=category, source_type=source_type)  # 过滤条件

        #ChromaDB内存储：embeddings 嵌入向量 ,documents 文本内容 ,metadatas 元数据
        #此处只提取文档内容和元数据
        corpus = col.get(where=where, include=["documents", "metadatas"]) if where else col.get(
            include=["documents", "metadatas"]
        )
        all_ids: list[str] = list(corpus.get("ids") or [])
        all_docs: list[str] = list(corpus.get("documents") or [])
        all_metas: list[dict[str, Any]] = list(corpus.get("metadatas") or [])
        if not all_ids:
            return []

        doc_map = {
            doc_id: (doc, meta or {})
            for doc_id, doc, meta in zip(all_ids, all_docs, all_metas, strict=False)
        } #键值对

        # 路 1：ChromaDB 向量语义召回
        n_results = min(recall_k, len(all_ids)) # 最多召回数量
        vector_ids: list[str] = []
        try:
            vec_res = col.query(
                query_texts=[query],
                n_results=n_results,
                where=where, # 过滤条件
            )
            vector_ids = list((vec_res.get("ids") or [[]])[0])
        except Exception as exc:
            logger.warning(f"[HybridRetriever] 向量检索异常，降级为纯 BM25 召回: {exc}")

        # 路 2：时尚词表增强 Jieba BM25 关键词召回
        tokenized_corpus = [tokenize_fashion_text(doc) for doc in all_docs]
        bm25 = BM25Okapi(tokenized_corpus)  # BM25 模型
        query_tokens = tokenize_fashion_text(query)  # jieba 问题分词
        bm25_scores = bm25.get_scores(query_tokens)  # BM25 计分
        bm25_ranked = sorted(
            zip(all_ids, bm25_scores, strict=False),
            key=lambda x: x[1],
            reverse=True,
        )  # BM25 排序
        bm25_ids = [doc_id for doc_id, score in bm25_ranked[:n_results] if score > 0]

        fused = rrf_fuse(vector_ids, bm25_ids)[:top_k]   # RRF 融合排名计分
        results: list[RetrievedChunk] = []
        for doc_id, score in fused:
            if doc_id not in doc_map:
                continue
            text, meta = doc_map[doc_id]
            results.append(
                RetrievedChunk(
                    chunk_id=doc_id,
                    text=text,
                    metadata=meta,
                    score=round(score, 6),
                    citation_label=_format_citation_label(meta),
                )
            )
        return results


