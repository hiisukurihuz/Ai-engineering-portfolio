"""知识库检查、向量库构建、BM25 同步与 Redis 缓存版本联动。"""

import importlib.util
import json
import os
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Optional

from app.infrastructure.logging.logger import logger
from app.infrastructure.redis.faq_cache import bump_kb_version
from app.rag.bm25_index import ensure_bm25_ready, get_bm25_status, rebuild_bm25_index
from app.rag.config import RagConfig, get_rag_config
from app.rag.documents import build_knowledge_fingerprint, load_document_chunks
from app.rag.embeddings import embed_texts, resolve_embedding_model_name
from app.rag.errors import RagDependencyError, RagError


@lru_cache(maxsize=4)
def get_chroma_client(persist_dir: str) -> Any:
    """创建并缓存 Chroma 持久化客户端（关闭匿名遥测）。"""
    try:
        import chromadb
        from chromadb.config import Settings as ChromaSettings
    except ImportError as exc:
        raise RagDependencyError("chromadb 未安装") from exc

    path = Path(persist_dir)
    path.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(
        path=str(path),
        settings=ChromaSettings(anonymized_telemetry=False),
    )


def get_collection(client: Any, collection_name: str, create: bool = False) -> Any:
    """获取或创建指定余弦距离 Collection。"""
    if create:
        return client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
        )
    return client.get_collection(name=collection_name)


def _manifest_path(config: RagConfig) -> Path:
    return config.persist_dir / "rag_manifest.json"


def load_manifest(config: RagConfig) -> dict[str, Any]:
    """读取知识库构建清单，缺失或损坏返回空字典。"""
    path = _manifest_path(config)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_manifest(config: RagConfig, payload: dict[str, Any]) -> None:
    config.persist_dir.mkdir(parents=True, exist_ok=True)
    target = _manifest_path(config)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(target)


def is_knowledge_base_ready(config: Optional[RagConfig] = None) -> bool:
    """校验清单指纹是否一致且 Chroma Collection 非空。"""
    cfg = config or get_rag_config()
    manifest = load_manifest(cfg)
    if not manifest:
        return False
    if manifest.get("fingerprint") != build_knowledge_fingerprint(cfg):
        return False

    try:
        client = get_chroma_client(str(cfg.persist_dir))
        collection = get_collection(client, cfg.collection_name)
        return int(collection.count()) > 0
    except Exception:
        return False


@contextmanager
def _ingest_lock(config: RagConfig) -> Iterator[bool]:
    """基于 O_CREAT | O_EXCL 原子文件锁防止多 worker 并发重建。"""
    config.persist_dir.mkdir(parents=True, exist_ok=True)
    lock_path = config.persist_dir / ".rag_ingest.lock"
    fd: Optional[int] = None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        for _ in range(120):
            if is_knowledge_base_ready(config):
                yield False
                return
            time.sleep(1)
        raise RagError("另一个知识库重建任务正在执行，锁等待超时") from None

    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        fd = None
        yield True
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink()
        except OSError:
            pass


def _summary(
    config: RagConfig,
    manifest: dict[str, Any],
    *,
    skipped: bool = False,
    kb_version: Optional[int] = None,
) -> dict[str, Any]:
    result = {
        "ready": True,
        "skipped": skipped,
        "collection": config.collection_name,
        "document_count": int(manifest.get("document_count", 0)),
        "fingerprint": manifest.get("fingerprint", ""),
        "embedding_model": resolve_embedding_model_name(config.embedding_model),
    }
    if kb_version is not None:
        result["kb_version"] = kb_version
    return result


def ingest_knowledge(
    config: Optional[RagConfig] = None,
    force: bool = False,
) -> dict[str, Any]:
    """执行切块、向量入库、同步重建内存 BM25，并在重建成功时递增 cs:kb_version。"""
    cfg = config or get_rag_config()
    cfg.knowledge_dir.mkdir(parents=True, exist_ok=True)
    cfg.persist_dir.mkdir(parents=True, exist_ok=True)

    chunks = load_document_chunks(cfg)
    if not chunks:
        raise RagError("knowledge 目录下未找到可导入的支持文件（.md / .txt / .pdf）")

    fingerprint = build_knowledge_fingerprint(cfg)
    if not force and is_knowledge_base_ready(cfg):
        ensure_bm25_ready(cfg)
        return _summary(cfg, load_manifest(cfg), skipped=True)

    with _ingest_lock(cfg) as acquired:
        if not acquired:
            ensure_bm25_ready(cfg)
            return _summary(cfg, load_manifest(cfg), skipped=True)
        if not force and is_knowledge_base_ready(cfg):
            ensure_bm25_ready(cfg)
            return _summary(cfg, load_manifest(cfg), skipped=True)

        client = get_chroma_client(str(cfg.persist_dir))
        try:
            client.delete_collection(cfg.collection_name)
        except Exception:
            pass

        collection = get_collection(client, cfg.collection_name, create=True)
        batch_size = 64
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            vectors = embed_texts([item.text for item in batch], cfg)
            collection.upsert(
                ids=[item.chunk_id for item in batch],
                documents=[item.text for item in batch],
                embeddings=vectors,
                metadatas=[item.metadata for item in batch],
            )

        count = int(collection.count())
        manifest = {
            "fingerprint": fingerprint,
            "collection_name": cfg.collection_name,
            "embedding_model": resolve_embedding_model_name(cfg.embedding_model),
            "chunk_size": cfg.chunk_size,
            "chunk_overlap": cfg.chunk_overlap,
            "document_count": count,
        }
        _write_manifest(cfg, manifest)

        # 同步重建内存 BM25 索引并递增 Redis 缓存版本，使旧 FAQ 缓存瞬间失效
        rebuild_bm25_index(chunks, fingerprint)
        kb_version = bump_kb_version()
        logger.info("知识库重建完成 | chunks=%s | kb_version=%s", count, kb_version)
        return _summary(cfg, manifest, skipped=False, kb_version=kb_version)


def ensure_knowledge_base_ready(force: bool = False) -> dict[str, Any]:
    """确保向量库与内存 BM25 索引均已就绪。"""
    return ingest_knowledge(force=force)


def get_knowledge_status() -> dict[str, Any]:
    """返回向量库、BM25 内存索引与可选依赖的完整状态摘要。"""
    cfg = get_rag_config()
    manifest = load_manifest(cfg)
    status: dict[str, Any] = {
        "ready": False,
        "collection": cfg.collection_name,
        "knowledge_dir": str(cfg.knowledge_dir),
        "persist_dir": str(cfg.persist_dir),
        "document_count": int(manifest.get("document_count", 0)),
        "embedding_model": resolve_embedding_model_name(cfg.embedding_model),
        "manifest": manifest,
        "bm25": get_bm25_status(),
        "dependencies": {
            "chromadb": importlib.util.find_spec("chromadb") is not None,
            "sentence_transformers": importlib.util.find_spec("sentence_transformers") is not None,
            "jieba": importlib.util.find_spec("jieba") is not None,
            "rank_bm25": importlib.util.find_spec("rank_bm25") is not None,
        },
    }
    try:
        status["ready"] = is_knowledge_base_ready(cfg)
    except Exception as exc:
        status["error"] = type(exc).__name__
    return status
