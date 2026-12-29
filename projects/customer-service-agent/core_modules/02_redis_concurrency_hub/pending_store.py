"""挂起售后槽位存储（Redis WATCH/MULTI/EXEC 乐观锁 + 内存降级）。

用途：
  在多轮追问（缺失 order_no / reason）期间保存当前用户的半成品售后意图槽位；
  通过 WATCH + MULTI/EXEC 乐观锁防止用户快速连发消息导致字段相互覆盖；
  Redis 不可用时平滑降级为进程内 threading.Lock + TTL 字典。
"""

import json
import threading
import time
from typing import Any, Optional

from redis.exceptions import RedisError, WatchError

from app.config.settings import settings
from app.infrastructure.logging.logger import logger
from app.infrastructure.redis.client import get_redis_client

PENDING_KEY_PREFIX = "cs:pending"
_MAX_WATCH_RETRIES = 3

_mem_lock = threading.Lock()
_mem_pending: dict[int, dict[str, Any]] = {}


def pending_session_key(user_id: int) -> str:
    """生成挂起槽位 Redis Key：cs:pending:{user_id}。"""
    return f"{PENDING_KEY_PREFIX}:{user_id}"


def _merge_payload(
    old: dict[str, Any],
    *,
    intent: Optional[str],
    order_no: Optional[str],
    reason: Optional[str],
    missing_fields: Optional[list[str]],
    stage: str,
) -> dict[str, Any]:
    """合并新旧槽位字段（显式传入空列表时允许清空 missing_fields）。"""
    return {
        "intent": intent if intent is not None else old.get("intent"),
        "order_no": order_no if order_no is not None else old.get("order_no"),
        "reason": reason if reason else old.get("reason"),
        "missing_fields": (
            list(missing_fields)
            if missing_fields is not None
            else list(old.get("missing_fields", []))
        ),
        "stage": stage,
    }


def _set_memory_pending(
    user_id: int,
    *,
    intent: Optional[str],
    order_no: Optional[str],
    reason: Optional[str],
    missing_fields: Optional[list[str]],
    stage: str,
    ttl: int,
) -> dict[str, Any]:
    with _mem_lock:
        now = time.monotonic()
        old = _mem_pending.get(user_id, {})
        if old and old.get("_expires_at", 0) <= now:
            old = {}
        merged = _merge_payload(
            old,
            intent=intent,
            order_no=order_no,
            reason=reason,
            missing_fields=missing_fields,
            stage=stage,
        )
        _mem_pending[user_id] = {**merged, "_expires_at": now + ttl}
        return merged


def set_pending_session(
    user_id: int,
    *,
    intent: Optional[str] = None,
    order_no: Optional[str] = None,
    reason: Optional[str] = None,
    missing_fields: Optional[list[str]] = None,
    stage: str = "init",
    ttl: Optional[int] = None,
) -> dict[str, Any]:
    """保存或合并用户挂起槽位（优先 Redis 乐观锁事务，异常降级内存锁）。"""
    ttl_seconds = ttl if ttl is not None else settings.AFTERSALE_SESSION_TTL
    client = get_redis_client()
    if client is not None:
        key = pending_session_key(user_id)
        try:
            with client.pipeline() as pipe:
                for attempt in range(1, _MAX_WATCH_RETRIES + 1):
                    try:
                        pipe.watch(key)
                        raw = pipe.get(key)
                        old = json.loads(raw) if raw else {}
                        merged = _merge_payload(
                            old,
                            intent=intent,
                            order_no=order_no,
                            reason=reason,
                            missing_fields=missing_fields,
                            stage=stage,
                        )
                        pipe.multi()
                        pipe.set(
                            key,
                            json.dumps(merged, ensure_ascii=False),
                            ex=ttl_seconds,
                        )
                        pipe.execute()
                        logger.debug(
                            "Redis 挂起槽位更新成功 | uid=%s | stage=%s | attempt=%s",
                            user_id,
                            stage,
                            attempt,
                        )
                        return merged
                    except WatchError:
                        logger.warning(
                            "Redis 挂起槽位乐观锁冲突重试 | uid=%s | attempt=%s/%s",
                            user_id,
                            attempt,
                            _MAX_WATCH_RETRIES,
                        )
                        continue
                    finally:
                        pipe.reset()
        except (RedisError, ValueError, TypeError) as exc:
            logger.warning(
                "Redis 写入挂起槽位失败，降级内存存储 | uid=%s | err=%s",
                user_id,
                type(exc).__name__,
            )

    merged = _set_memory_pending(
        user_id,
        intent=intent,
        order_no=order_no,
        reason=reason,
        missing_fields=missing_fields,
        stage=stage,
        ttl=ttl_seconds,
    )
    logger.debug("内存挂起槽位已更新 | uid=%s | stage=%s", user_id, stage)
    return merged


def get_pending_session(user_id: int) -> Optional[dict[str, Any]]:
    """读取当前用户的挂起槽位；不存在或过期返回 None。"""
    client = get_redis_client()
    if client is not None:
        try:
            raw = client.get(pending_session_key(user_id))
            if raw:
                return json.loads(raw)
        except (RedisError, ValueError, TypeError) as exc:
            logger.warning(
                "Redis 读取挂起槽位失败，尝试读取内存兜底 | uid=%s | err=%s",
                user_id,
                type(exc).__name__,
            )

    with _mem_lock:
        record = _mem_pending.get(user_id)
        if not record:
            return None
        if record.get("_expires_at", 0) <= time.monotonic():
            _mem_pending.pop(user_id, None)
            return None
        return {k: v for k, v in record.items() if k != "_expires_at"}


def clear_pending_session(user_id: int) -> None:
    """清理指定用户的挂起槽位（同时清除 Redis 与内存副本）。"""
    client = get_redis_client()
    if client is not None:
        try:
            client.delete(pending_session_key(user_id))
        except RedisError as exc:
            logger.warning(
                "Redis 删除挂起槽位失败 | uid=%s | err=%s",
                user_id,
                type(exc).__name__,
            )

    with _mem_lock:
        _mem_pending.pop(user_id, None)


def clear_memory_pending_store() -> None:
    """清空全部内存挂起槽位（仅供测试隔离调用）。"""
    with _mem_lock:
        _mem_pending.clear()
