"""中文 Embedding 懒加载单例（含离线防坑与失效本地路径自愈）。

工程要点：
  1. 若配置了不存在的本地磁盘路径，自动告警并回退默认中文模型 BAAI/bge-small-zh-v1.5；
  2. 在延迟导入 sentence_transformers 前遵循 HF_HUB_OFFLINE 标记，并优先使用
     local_files_only=True 命中本地缓存，避免离线或内网环境下启动卡死；
  3. 针对 BGE 中文模型在查询侧自动添加官方推荐检索指令前缀，提升召回精度。
"""

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from app.infrastructure.logging.logger import logger
from app.rag.config import DEFAULT_ZH_EMBEDDING_MODEL, RagConfig
from app.rag.errors import RagDependencyError

_BGE_ZH_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
_WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")


def resolve_embedding_model_name(configured_name: str) -> str:
    """校验模型配置：若是本地磁盘路径且不存在，则回退默认中文模型。"""
    name = (configured_name or "").strip()
    if not name:
        return DEFAULT_ZH_EMBEDDING_MODEL

    looks_like_local = (
        bool(_WINDOWS_ABS_RE.match(name))
        or name.startswith(("./", "../", "/", "\\"))
        or name.count("/") > 1
        or "\\" in name
    )
    if looks_like_local and not Path(name).exists():
        logger.warning(
            "配置的本地 Embedding 路径不存在，自动切换默认中文模型 | configured=%s | fallback=%s",
            name,
            DEFAULT_ZH_EMBEDDING_MODEL,
        )
        return DEFAULT_ZH_EMBEDDING_MODEL
    return name


@lru_cache(maxsize=4)
def _load_model(model_name: str, offline_only: bool):
    """按模型名懒加载并缓存 SentenceTransformer 实例。"""
    if offline_only:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"

    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:
        raise RagDependencyError("sentence-transformers 未安装") from exc

    # 优先尝试纯本地缓存加载，已缓存时零网络请求瞬间启动
    try:
        model = SentenceTransformer(model_name, local_files_only=True)
        logger.info("Embedding 模型从本地缓存加载成功 | model=%s", model_name)
        return model
    except Exception as local_exc:
        if offline_only:
            raise RagDependencyError(
                f"离线模式下未在本地缓存找到模型 {model_name}: {type(local_exc).__name__}"
            ) from local_exc

    logger.info("本地缓存未命中，开始拉取 Embedding 模型 | model=%s", model_name)
    return SentenceTransformer(model_name)


def embed_texts(texts: Iterable[str], config: RagConfig) -> list[list[float]]:
    """批量生成 L2 归一化文档向量。"""
    items = list(texts)
    if not items:
        return []
    model_name = resolve_embedding_model_name(config.embedding_model)
    model = _load_model(model_name, config.hf_hub_offline)
    vectors = model.encode(
        items,
        normalize_embeddings=True,
        show_progress_bar=False,
    )
    return [vector.tolist() for vector in vectors]


def embed_query(text: str, config: RagConfig) -> list[float]:
    """生成单条查询向量（中文 BGE 自动补全官方查询指令前缀）。"""
    model_name = resolve_embedding_model_name(config.embedding_model)
    query_text = text
    lower_name = model_name.lower()
    if "bge-" in lower_name and "zh" in lower_name:
        query_text = f"{_BGE_ZH_QUERY_PREFIX}{text}"
    return embed_texts([query_text], config)[0]


def clear_embedding_cache() -> None:
    """清空模型实例缓存（供测试使用）。"""
    _load_model.cache_clear()
