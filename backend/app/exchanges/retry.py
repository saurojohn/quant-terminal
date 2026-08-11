"""交易所请求的重试与退避策略。

**分工**:主动限速交给 ccxt 自带的 `enableRateLimit`——它内置了每家交易所的
限额参数,我们没有理由重造一个更差的。这里只补 ccxt 不做的事:被限频/网络
故障后的**反应式重试**,带次数上限、指数退避、抖动。

**关于 Retry-After**:ccxt 的异常对象只携带一条消息字符串,不暴露结构化的
HTTP 状态码或响应头(已核实:`RateLimitExceeded.args` 仅有 message)。因此
只能从消息文本里尽力解析 Retry-After;解析不到就退回指数退避。这是 ccxt
的限制,不是本模块的偷懒——所以解析失败必须是**正常路径**而非异常路径。
"""

import asyncio
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import ccxt

# 匹配 "Retry-After: 30" / "retry_after=30" / '"retry_after":30' 等常见写法。
_RETRY_AFTER_PATTERN = re.compile(r"retry[-_ ]?after\D{0,4}(\d+(?:\.\d+)?)", re.IGNORECASE)

RETRYABLE_EXCEPTIONS: tuple[type[Exception], ...] = (
    ccxt.RateLimitExceeded,
    ccxt.DDoSProtection,
    ccxt.RequestTimeout,
    ccxt.ExchangeNotAvailable,
    ccxt.NetworkError,
)
"""可重试的异常。全部是 NetworkError 的子类或其本身——业务性错误
(BadSymbol、NotSupported 等)重试没有意义,直接向上抛。"""


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_delay: float = 0.5
    max_delay: float = 60.0
    jitter_ratio: float = 0.1
    """抖动比例。多个 worker 同时被限频时,避免它们在同一时刻齐步重试。"""


def parse_retry_after(message: str) -> float | None:
    """从异常消息里尽力解析 Retry-After 秒数,解析不到返回 None。"""
    match = _RETRY_AFTER_PATTERN.search(message)
    if match is None:
        return None
    try:
        seconds = float(match.group(1))
    except ValueError:  # pragma: no cover — 正则已保证是数字字面量
        return None
    return seconds if seconds >= 0 else None


def compute_delay(
    attempt: int,
    policy: RetryPolicy,
    retry_after: float | None,
    rng: random.Random | None = None,
) -> float:
    """计算第 attempt 次失败后的等待时长(attempt 从 1 起)。

    交易所给出的 Retry-After 作为**下界**而非直接采用:交易所说"30 秒后再来",
    那 30 秒内重试必然再次失败;但退避算出的值更大时应当尊重更大的那个。
    """
    # 2.0 而非 2:int ** int 在 typeshed 里返回 Any(负指数会得到 float),
    # 会让整条表达式的类型退化。
    backoff = min(policy.base_delay * (2.0 ** (attempt - 1)), policy.max_delay)
    delay = max(backoff, retry_after) if retry_after is not None else backoff
    jitter = delay * policy.jitter_ratio
    if jitter > 0:
        delay += rng.uniform(-jitter, jitter) if rng is not None else random.uniform(-jitter, jitter)
    return max(delay, 0.0)


async def with_retry[T](
    operation: Callable[[], Awaitable[T]],
    policy: RetryPolicy | None = None,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: random.Random | None = None,
) -> T:
    """执行 operation,遇到可重试异常时按 policy 退避重试。

    重试次数耗尽后**向上抛出最后一次的异常**——请求可以失败,但不能被静默吞掉
    (调用方需要知道这批数据没拉到,否则回填任务会以为自己成功了)。

    Args:
        operation: 无参协程工厂。每次重试都会重新调用它,所以不要传入
            已经 await 过的协程对象。
        sleep: 注入点,测试中替换以避免真实等待。
    """
    effective_policy = policy if policy is not None else RetryPolicy()
    last_exception: Exception | None = None

    for attempt in range(1, effective_policy.max_attempts + 1):
        try:
            return await operation()
        except RETRYABLE_EXCEPTIONS as exc:
            last_exception = exc
            if attempt >= effective_policy.max_attempts:
                break
            delay = compute_delay(
                attempt, effective_policy, parse_retry_after(str(exc)), rng=rng
            )
            await sleep(delay)

    assert last_exception is not None
    raise last_exception
