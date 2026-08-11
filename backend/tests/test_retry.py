"""重试与退避策略(Task 4)。

`sleep` 全部注入为记录用的假函数——测试不真实等待,但会断言等待了多久。
"""

import random
from collections.abc import Callable

import ccxt
import pytest

from app.exchanges.retry import (
    RetryPolicy,
    compute_delay,
    parse_retry_after,
    with_retry,
)

NO_JITTER = RetryPolicy(max_attempts=4, base_delay=1.0, max_delay=60.0, jitter_ratio=0.0)


def _recording_sleep(recorded: list[float]) -> Callable[[float], object]:
    async def sleep(seconds: float) -> None:
        recorded.append(seconds)

    return sleep


class TestParseRetryAfter:
    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("gate 429 Retry-After: 30", 30.0),
            ("retry_after=15", 15.0),
            ('{"retry_after":7}', 7.0),
            ("Retry After 2.5 seconds", 2.5),
            ("RETRY-AFTER: 1", 1.0),
        ],
    )
    def test_parses_common_formats(self, message: str, expected: float) -> None:
        assert parse_retry_after(message) == expected

    @pytest.mark.parametrize(
        "message",
        [
            "gate GET https://api.gateio.ws 429 Too Many Requests",
            "connection reset by peer",
            "",
        ],
    )
    def test_returns_none_when_absent(self, message: str) -> None:
        """解析不到是**正常路径**——ccxt 不暴露响应头,多数 429 消息里并没有
        Retry-After,此时应安静地退回指数退避。"""
        assert parse_retry_after(message) is None


class TestComputeDelay:
    def test_exponential_backoff_without_jitter(self) -> None:
        delays = [compute_delay(a, NO_JITTER, None) for a in (1, 2, 3, 4)]
        assert delays == [1.0, 2.0, 4.0, 8.0]

    def test_respects_max_delay_cap(self) -> None:
        policy = RetryPolicy(base_delay=1.0, max_delay=5.0, jitter_ratio=0.0)
        assert compute_delay(10, policy, None) == 5.0

    def test_retry_after_acts_as_floor_not_override(self) -> None:
        """交易所说 30 秒,退避算出 1 秒 → 取 30(否则必然再次被拒)。"""
        assert compute_delay(1, NO_JITTER, retry_after=30.0) == 30.0

    def test_backoff_wins_when_larger_than_retry_after(self) -> None:
        """退避已经涨到 8 秒,交易所只说 2 秒 → 取 8,尊重更保守的那个。"""
        assert compute_delay(4, NO_JITTER, retry_after=2.0) == 8.0

    def test_jitter_stays_within_ratio(self) -> None:
        policy = RetryPolicy(base_delay=10.0, jitter_ratio=0.1)
        rng = random.Random(42)
        for _ in range(50):
            delay = compute_delay(1, policy, None, rng=rng)
            assert 9.0 <= delay <= 11.0

    def test_never_negative(self) -> None:
        policy = RetryPolicy(base_delay=0.0, jitter_ratio=1.0)
        assert compute_delay(1, policy, None) >= 0.0


class TestWithRetry:
    async def test_returns_immediately_on_success(self) -> None:
        recorded: list[float] = []

        async def operation() -> str:
            return "ok"

        result = await with_retry(operation, NO_JITTER, sleep=_recording_sleep(recorded))  # type: ignore[arg-type]

        assert result == "ok"
        assert recorded == []

    async def test_retries_then_succeeds(self) -> None:
        recorded: list[float] = []
        attempts = 0

        async def operation() -> str:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise ccxt.RateLimitExceeded("429 Too Many Requests")
            return "ok"

        result = await with_retry(operation, NO_JITTER, sleep=_recording_sleep(recorded))  # type: ignore[arg-type]

        assert result == "ok"
        assert attempts == 3
        assert recorded == [1.0, 2.0]

    async def test_honors_retry_after_from_message(self) -> None:
        recorded: list[float] = []
        attempts = 0

        async def operation() -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ccxt.DDoSProtection("429 Retry-After: 20")
            return "ok"

        await with_retry(operation, NO_JITTER, sleep=_recording_sleep(recorded))  # type: ignore[arg-type]

        assert recorded == [20.0]

    async def test_raises_last_exception_after_exhausting_attempts(self) -> None:
        """请求可以失败,但不能被静默吞掉——回填任务必须知道这批数据没拉到。"""
        recorded: list[float] = []
        attempts = 0

        async def operation() -> str:
            nonlocal attempts
            attempts += 1
            raise ccxt.RateLimitExceeded(f"failure #{attempts}")

        with pytest.raises(ccxt.RateLimitExceeded, match="failure #4"):
            await with_retry(operation, NO_JITTER, sleep=_recording_sleep(recorded))  # type: ignore[arg-type]

        assert attempts == 4
        assert recorded == [1.0, 2.0, 4.0]

    async def test_does_not_retry_business_errors(self) -> None:
        """BadSymbol 之类重试没有意义,应当立刻上抛。"""
        recorded: list[float] = []
        attempts = 0

        async def operation() -> str:
            nonlocal attempts
            attempts += 1
            raise ccxt.BadSymbol("no such market")

        with pytest.raises(ccxt.BadSymbol):
            await with_retry(operation, NO_JITTER, sleep=_recording_sleep(recorded))  # type: ignore[arg-type]

        assert attempts == 1
        assert recorded == []

    async def test_calls_operation_factory_fresh_each_attempt(self) -> None:
        """operation 必须是协程工厂而非协程对象——协程不能被重复 await。"""
        recorded: list[float] = []
        created = 0

        async def operation() -> str:
            nonlocal created
            created += 1
            if created < 2:
                raise ccxt.NetworkError("boom")
            return "ok"

        await with_retry(operation, NO_JITTER, sleep=_recording_sleep(recorded))  # type: ignore[arg-type]
        assert created == 2
