"""分布式防重幂等锁与视觉核验滑动窗口限流器。

职责：
  1. 分布式防重锁：cs:idem:{user_id}:{order_no}:{intent}（SET NX EX 120s），
     Redis 不可用时平滑放行至 MySQL 唯一约束 + 业务状态检查兜底；
  2. 视觉接口限流：cs:rl:vision:{user_id}（60s 内最多 5 次），
     Redis 在线时走原子 Lua ZSET 滑动窗口；Redis 不可用时降级为进程内 deque 滑窗。
"""

import threading
import time
from collections import deque
from typing import Optional
from uuid import uuid4

from redis.exceptions import RedisError

from app.config.settings import settings
from app.infrastructure.logging.logger import logger
from app.infrastructure.redis.client import get_redis_client

IDEM_KEY_PREFIX = "cs:idem"
VISION_RL_KEY_PREFIX = "cs:rl:vision"

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
local current = redis.call('ZCARD', key)
if current >= limit then
    return {0, 0}
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
return {1, limit - current - 1}
"""

_mem_rl_lock = threading.Lock()
_mem_rl_windows: dict[int, deque[float]] = {}


def idempotency_lock_key(user_id: int, order_no: str, intent: str) -> str:
    """生成分布式防重锁 Key：cs:idem:{user_id}:{order_no}:{intent}。"""
    return f"{IDEM_KEY_PREFIX}:{user_id}:{order_no.upper()}:{intent}"


def acquire_idempotency_lock(
    user_id: int,
    order_no: str,
    intent: str,
    *,
    ttl: Optional[int] = None,
) -> bool:
    """尝试获取防重锁；成功返回 True，重复请求返回 False；Redis 故障时放行兜底。"""
    if not order_no:
        return True

    client = get_redis_client()
    if client is None:
        return True

    window = ttl if ttl is not None else settings.AFTERSALE_IDEMPOTENT_WINDOW
    key = idempotency_lock_key(user_id, order_no, intent)
    try:
        acquired = client.set(key, "1", nx=True, ex=window)
        return bool(acquired)
    except RedisError as exc:
        logger.warning(
            "Redis 获取防重锁失败，放行至 MySQL 唯一约束兜底 | uid=%s | order=%s | err=%s",
            user_id,
            order_no,
            type(exc).__name__,
        )
        return True


def release_idempotency_lock(user_id: int, order_no: str, intent: str) -> None:
    """主动释放分布式防重锁（如校验未通过或事务回滚后调用）。"""
    if not order_no:
        return
    client = get_redis_client()
    if client is None:
        return
    try:
        client.delete(idempotency_lock_key(user_id, order_no, intent))
    except RedisError as exc:
        logger.warning(
            "Redis 释放防重锁失败 | uid=%s | order=%s | err=%s",
            user_id,
            order_no,
            type(exc).__name__,
        )


def vision_rate_limit_key(user_id: int) -> str:
    """生成视觉接口限流 Key：cs:rl:vision:{user_id}。"""
    return f"{VISION_RL_KEY_PREFIX}:{user_id}"


def _check_memory_sliding_window(
    user_id: int,
    *,
    limit: int,
    window_seconds: int,
) -> tuple[bool, int]:
    now = time.monotonic()
    cutoff = now - window_seconds
    with _mem_rl_lock:
        bucket = _mem_rl_windows.setdefault(user_id, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return False, 0
        bucket.append(now)
        return True, max(0, limit - len(bucket))


def check_vision_rate_limit(
    user_id: int,
    *,
    limit: Optional[int] = None,
    window_seconds: Optional[int] = None,
) -> tuple[bool, int]:
    """检查用户视觉核验请求是否超出滑动窗口配额，返回 (是否允许, 剩余次数)。"""
    max_calls = limit if limit is not None else settings.VISION_RATE_LIMIT_MAX
    window = window_seconds if window_seconds is not None else settings.VISION_RATE_LIMIT_WINDOW

    client = get_redis_client()
    if client is not None:
        key = vision_rate_limit_key(user_id)
        now_ms = int(time.time() * 1000)
        window_ms = int(window * 1000)
        member = f"{now_ms}:{uuid4().hex[:8]}"
        try:
            res = client.eval(_SLIDING_WINDOW_LUA, 1, key, now_ms, window_ms, max_calls, member)
            allowed = bool(int(res[0]))
            remaining = int(res[1])
            return allowed, remaining
        except RedisError as exc:
            logger.warning(
                "Redis 视觉限流异常，退化为进程内滑窗限流 | uid=%s | err=%s",
                user_id,
                type(exc).__name__,
            )

    return _check_memory_sliding_window(
        user_id,
        limit=max_calls,
        window_seconds=window,
    )


def clear_vision_rate_limit(user_id: int) -> None:
    """清理指定用户的视觉限流计数（供测试清理）。"""
    client = get_redis_client()
    if client is not None:
        try:
            client.delete(vision_rate_limit_key(user_id))
        except RedisError:
            pass
    with _mem_rl_lock:
        _mem_rl_windows.pop(user_id, None)
