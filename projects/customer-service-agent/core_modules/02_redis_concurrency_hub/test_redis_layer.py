"""Step 1 验收测试：对话历史持久化表与 Redis 四合一中枢（在线 + 模拟断连双模式）。"""

import time
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import WatchError

from app.infrastructure.database.session import session_scope
from app.infrastructure.redis.client import (
    get_redis_client,
    override_redis_client,
    reset_redis_override,
)
from app.infrastructure.redis.faq_cache import (
    KB_VERSION_KEY,
    bump_kb_version,
    get_cached_faq,
    get_kb_version,
    set_cached_faq,
)
from app.infrastructure.redis.guards import (
    acquire_idempotency_lock,
    check_vision_rate_limit,
    clear_vision_rate_limit,
    release_idempotency_lock,
)
from app.infrastructure.redis.memory_store import (
    append_history_message,
    clear_history_cache,
    get_recent_history,
)
from app.infrastructure.redis.pending_store import (
    clear_memory_pending_store,
    clear_pending_session,
    get_pending_session,
    set_pending_session,
)
from app.models.chat_models import ChatMessage, ChatSession
from app.models.user_models import UserInfor
from app.repositories import chat_repo

TEST_UID_A = 99101
TEST_UID_B = 99102
TEST_SESS_A = "sess-step1-alpha"
TEST_SESS_B = "sess-step1-beta"


class _FailingPipeline:
    """模拟读写 Redis 时连接断开的 Pipeline。"""

    def __enter__(self) -> "_FailingPipeline":
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def reset(self) -> None:
        return None

    def __getattr__(self, _name: str) -> Any:
        def _raise(*_: Any, **__: Any) -> Any:
            raise RedisConnectionError("simulated redis down")

        return _raise


class _BrokenRedisClient:
    """模拟 Redis 断连时的故障客户端。"""

    def pipeline(self) -> _FailingPipeline:
        return _FailingPipeline()

    def __getattr__(self, _name: str) -> Any:
        def _raise(*_: Any, **__: Any) -> Any:
            raise RedisConnectionError("simulated redis down")

        return _raise


class _WatchConflictPipeline:
    """模拟首次乐观锁 WatchError 冲突、第二次重试成功的 Pipeline。"""

    def __init__(self, real_client: Any, trigger_once: list[bool]) -> None:
        self._real = real_client
        self._pipe = real_client.pipeline()
        self._trigger_once = trigger_once

    def __enter__(self) -> "_WatchConflictPipeline":
        self._pipe.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._pipe.__exit__(*args)

    def watch(self, key: str) -> Any:
        return self._pipe.watch(key)

    def get(self, key: str) -> Any:
        return self._pipe.get(key)

    def multi(self) -> Any:
        return self._pipe.multi()

    def set(self, key: str, val: str, **kwargs: Any) -> Any:
        return self._pipe.set(key, val, **kwargs)

    def execute(self) -> Any:
        if not self._trigger_once[0]:
            self._trigger_once[0] = True
            raise WatchError("simulated concurrent modification")
        return self._pipe.execute()

    def reset(self) -> Any:
        return self._pipe.reset()


class _WatchConflictRedisProxy:
    """代理真实 Redis，仅在首次 pipeline().execute() 注入一次 WatchError。"""

    def __init__(self, real_client: Any) -> None:
        self._real = real_client
        self._trigger_once = [False]

    def pipeline(self) -> _WatchConflictPipeline:
        return _WatchConflictPipeline(self._real, self._trigger_once)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _cleanup_db_users() -> None:
    with session_scope() as db:
        db.query(ChatMessage).filter(
            ChatMessage.user_id.in_([TEST_UID_A, TEST_UID_B])
        ).delete(synchronize_session=False)
        db.query(ChatSession).filter(
            ChatSession.user_id.in_([TEST_UID_A, TEST_UID_B])
        ).delete(synchronize_session=False)
        db.query(UserInfor).filter(
            UserInfor.id.in_([TEST_UID_A, TEST_UID_B])
        ).delete(synchronize_session=False)


@pytest.fixture(scope="module", autouse=True)
def step1_db_users():
    """为 Step 1 测试创建并清理独立测试用户（不干扰业务与其它测试）。"""
    _cleanup_db_users()
    with session_scope() as db:
        db.add(
            UserInfor(
                id=TEST_UID_A,
                username="__step1_test_a__",
                password="pbkdf2_sha256$1$salt$hash",
            )
        )
        db.add(
            UserInfor(
                id=TEST_UID_B,
                username="__step1_test_b__",
                password="pbkdf2_sha256$1$salt$hash",
            )
        )
    yield
    _cleanup_db_users()


@pytest.fixture(autouse=True)
def clean_redis_and_memory():
    """确保每个测试用例前后 Redis 测试键与内存降级状态干净隔离。"""
    reset_redis_override()
    clear_memory_pending_store()
    for uid in (TEST_UID_A, TEST_UID_B):
        clear_pending_session(uid)
        clear_vision_rate_limit(uid)
        release_idempotency_lock(uid, "ORD202609050004", "refund")
    for sess in (TEST_SESS_A, TEST_SESS_B):
        clear_history_cache(TEST_UID_A, sess)
        clear_history_cache(TEST_UID_B, sess)

    yield

    reset_redis_override()
    clear_memory_pending_store()
    for uid in (TEST_UID_A, TEST_UID_B):
        clear_pending_session(uid)
        clear_vision_rate_limit(uid)
        release_idempotency_lock(uid, "ORD202609050004", "refund")
    for sess in (TEST_SESS_A, TEST_SESS_B):
        clear_history_cache(TEST_UID_A, sess)
        clear_history_cache(TEST_UID_B, sess)


def test_chat_repo_persistence_and_usage_tracking():
    """MySQL chat_session & chat_message 应正确落库并统计消息数与用量。"""
    with session_scope() as db:
        chat_repo.add_message(
            db,
            session_id=TEST_SESS_A,
            user_id=TEST_UID_A,
            role="user",
            content="榨汁机刀片怎么安装？",
            intent="consult",
            request_id="req-db-1",
        )
        chat_repo.add_message(
            db,
            session_id=TEST_SESS_A,
            user_id=TEST_UID_A,
            role="assistant",
            content="请对准底座卡槽顺时针拧紧。",
            intent="consult",
            sources=[{"source": "榨汁机说明.md", "score": 0.91}],
            action={"type": "NONE"},
            usage={
                "input_tokens": 120,
                "output_tokens": 45,
                "total_tokens": 165,
                "cache_read_tokens": 30,
                "llm_calls": 1,
            },
            cached=False,
            latency_ms=420,
            request_id="req-db-1",
            last_order_no="ORD202609050004",
        )

    with session_scope() as db:
        sess = chat_repo.get_session_by_id(db, session_id=TEST_SESS_A, user_id=TEST_UID_A)
        assert sess is not None
        assert sess.message_count == 2
        assert sess.last_order_no == "ORD202609050004"
        assert "榨汁机" in sess.title

        msgs = chat_repo.list_session_messages(db, session_id=TEST_SESS_A, user_id=TEST_UID_A)
        assert len(msgs) == 2
        assert msgs[1].total_tokens == 165
        assert msgs[1].cache_read_tokens == 30
        assert msgs[1].sources_json == [{"source": "榨汁机说明.md", "score": 0.91}]

        assert chat_repo.delete_session(db, session_id=TEST_SESS_A, user_id=TEST_UID_A) is True
        assert chat_repo.get_session_by_id(db, session_id=TEST_SESS_A, user_id=TEST_UID_A) is None


def test_redis_pending_optimistic_lock_merge_and_retry():
    """有 Redis 模式：挂起槽位支持字段合并、显式清空 missing_fields 与 WatchError 重试。"""
    real = get_redis_client()
    assert real is not None, "本机 Redis 应当连通"

    proxy = _WatchConflictRedisProxy(real)
    override_redis_client(proxy, active=True)

    set_pending_session(
        TEST_UID_A,
        intent="refund",
        missing_fields=["order_no", "reason"],
        stage="awaiting_order_no",
    )
    assert proxy._trigger_once[0] is True  # 确实触发过 WatchError 并重试成功

    reset_redis_override()
    merged = set_pending_session(
        TEST_UID_A,
        order_no="ORD202609050004",
        missing_fields=[],
        stage="awaiting_reason",
    )
    assert merged["intent"] == "refund"
    assert merged["order_no"] == "ORD202609050004"
    assert merged["missing_fields"] == []
    assert merged["stage"] == "awaiting_reason"

    loaded = get_pending_session(TEST_UID_A)
    assert loaded == merged

    clear_pending_session(TEST_UID_A)
    assert get_pending_session(TEST_UID_A) is None


def test_redis_memory_store_window_trim():
    """有 Redis 模式：短期记忆 List 应保持时间顺序并按 max_messages 截断。"""
    for idx in range(5):
        ok = append_history_message(
            TEST_UID_A,
            TEST_SESS_B,
            role="user" if idx % 2 == 0 else "assistant",
            content=f"msg-{idx}",
            intent="consult",
            max_messages=3,
        )
        assert ok is True

    recent = get_recent_history(TEST_UID_A, TEST_SESS_B, limit=5, fallback_to_db=False)
    assert [m["content"] for m in recent] == ["msg-2", "msg-3", "msg-4"]


def test_redis_faq_cache_guards_and_kb_version_invalidation():
    """有 Redis 模式：验证防串单拦截、短词闸门、坏答案过滤与 kb_version 联动失效。"""
    real = get_redis_client()
    assert real is not None
    old_ver_raw = real.get(KB_VERSION_KEY)

    try:
        # 1. 非 consult 意图或含订单号必须物理旁路
        assert (
            set_cached_faq(
                "我想退掉订单 ORD202609050004",
                "已受理退款",
                intent="refund",
            )
            is False
        )
        assert (
            set_cached_faq(
                "帮我查一下 ORD202609050004 规则",
                "规则内容",
                intent="consult",
            )
            is False
        )
        assert get_cached_faq("ORD202609050004 怎么样了", intent="consult") is None

        # 2. 坏答案黑名单拒绝缓存
        assert set_cached_faq("无线鼠标如何配对？", "[Error] 模型超时", intent="consult") is False

        # 3. 正常静态咨询写入与 NFKC / 包含命中
        assert (
            set_cached_faq(
                "无线键盘鼠标怎么连接？",
                "请装入电池并将 USB 接收器插入电脑后按 Connect 键。",
                intent="consult",
                sources=[{"source": "faq.md", "score": 0.95}],
                saved_tokens=320,
            )
            is True
        )
        hit_exact = get_cached_faq("ＷＸ？无线键盘鼠标怎么连接！", intent="consult")
        # 含干扰前缀 "wx" 时走相似度/包含检查，纯全角标点走精确归一化
        assert hit_exact is None or hit_exact["similarity"] >= 0.85
        hit_norm = get_cached_faq("无线键盘鼠标怎么连接", intent="consult")
        assert hit_norm is not None
        assert hit_norm["similarity"] == 1.0
        assert hit_norm["saved_tokens"] == 320

        hit_contain = get_cached_faq("请问一下无线键盘鼠标怎么连接呀谢谢", intent="consult")
        assert hit_contain is not None
        assert hit_contain["similarity"] == 1.0

        # 短词低于 MIN_CONTAIN_LEN=6 不应误命中长缓存
        assert get_cached_faq("怎么办", intent="consult") is None

        # 4. 递增 kb_version 后旧缓存应 O(1) 瞬间失效
        ver_before = get_kb_version()
        ver_after = bump_kb_version()
        assert ver_after == ver_before + 1
        assert get_cached_faq("无线键盘鼠标怎么连接", intent="consult") is None
    finally:
        ver_now = get_kb_version()
        for v in range(1, ver_now + 2):
            real.delete(f"cs:faq_index:{v}")
        if old_ver_raw is None:
            real.delete(KB_VERSION_KEY)
        else:
            real.set(KB_VERSION_KEY, old_ver_raw)


def test_redis_guards_idempotency_and_vision_rate_limit():
    """有 Redis 模式：防重锁 SET NX EX 与 Lua 滑窗限流（60s 内 5 次通过、第 6 次拒绝）。"""
    assert acquire_idempotency_lock(TEST_UID_A, "ORD202609050004", "refund", ttl=30) is True
    assert acquire_idempotency_lock(TEST_UID_A, "ORD202609050004", "refund", ttl=30) is False
    release_idempotency_lock(TEST_UID_A, "ORD202609050004", "refund")
    assert acquire_idempotency_lock(TEST_UID_A, "ORD202609050004", "refund", ttl=30) is True

    for i in range(5):
        allowed, remaining = check_vision_rate_limit(TEST_UID_A, limit=5, window_seconds=60)
        assert allowed is True
        assert remaining == 4 - i

    blocked, remaining = check_vision_rate_limit(TEST_UID_A, limit=5, window_seconds=60)
    assert blocked is False
    assert remaining == 0


@pytest.mark.parametrize("mock_client", [None, _BrokenRedisClient()])
def test_redis_outage_graceful_degradation(mock_client: Any):
    """无 Redis / 断连降级模式：槽位、MySQL 记忆回源、FAQ 旁路、防重放行与内存限流全部可用。"""
    # 先在 MySQL 写入一条历史供 memory_store 断连时回源
    with session_scope() as db:
        chat_repo.add_message(
            db,
            session_id=TEST_SESS_B,
            user_id=TEST_UID_B,
            role="user",
            content="我的订单什么时候发货？",
            intent="consult",
            request_id="req-fallback",
        )

    override_redis_client(mock_client, active=True)
    try:
        # 1. pending_store 降级内存锁 + TTL 过期
        set_pending_session(
            TEST_UID_B,
            intent="exchange",
            missing_fields=["order_no"],
            stage="awaiting_order_no",
            ttl=1,
        )
        assert get_pending_session(TEST_UID_B)["intent"] == "exchange"
        time.sleep(1.1)
        assert get_pending_session(TEST_UID_B) is None

        # 2. memory_store 降级回源 MySQL
        assert append_history_message(TEST_UID_B, TEST_SESS_B, "user", "test") is False
        history = get_recent_history(TEST_UID_B, TEST_SESS_B, limit=5, fallback_to_db=True)
        assert len(history) >= 1
        assert history[-1]["content"] == "我的订单什么时候发货？"

        # 3. faq_cache 静默降级不抛异常
        assert set_cached_faq("榨汁机怎么安装", "装好刀片拧紧杯盖", intent="consult") is False
        assert get_cached_faq("榨汁机怎么安装", intent="consult") is None

        # 4. guards：防重锁放行交 MySQL 兜底，视觉限流退化为进程内滑窗仍拦截第 6 次
        assert acquire_idempotency_lock(TEST_UID_B, "ORD202609050004", "refund") is True
        assert acquire_idempotency_lock(TEST_UID_B, "ORD202609050004", "refund") is True

        for _ in range(5):
            allowed, _ = check_vision_rate_limit(TEST_UID_B, limit=5, window_seconds=60)
            assert allowed is True
        blocked, remaining = check_vision_rate_limit(TEST_UID_B, limit=5, window_seconds=60)
        assert blocked is False
        assert remaining == 0
    finally:
        reset_redis_override()
        with session_scope() as db:
            chat_repo.delete_session(db, session_id=TEST_SESS_B, user_id=TEST_UID_B)
