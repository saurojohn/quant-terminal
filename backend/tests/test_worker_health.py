"""arq worker 的存活判据(`services/worker_health.py`)。

与 `collector_health` 同一条原则:判据是"它真的在干活"留下的痕迹,不是
"进程还在"。fail-closed —— 拿不准一律判不健康。
"""

from app.services.worker_health import WORKER_HEALTH_KEY, worker_is_alive


class FakeRedis:
    def __init__(self, value: bytes | None) -> None:
        self._value = value
        self.asked: list[str] = []

    async def get(self, key: str) -> bytes | None:
        self.asked.append(key)
        return self._value


class TestWorkerHealth:
    async def test_a_recent_health_record_means_alive(self) -> None:
        redis = FakeRedis(b"Sep-01 20:00:00 j_complete=12 j_failed=0 j_ongoing=0 queued=0")
        assert await worker_is_alive(redis)  # type: ignore[arg-type]

    async def test_a_missing_record_means_dead(self) -> None:
        """arq 写这个键时带 TTL,过期即消失 —— 键不在就是最近没跑过循环。"""
        assert not await worker_is_alive(FakeRedis(None))  # type: ignore[arg-type]

    async def test_it_reads_the_key_arq_actually_writes(self) -> None:
        """键名写错的话这条检查会永远报"不健康",和它要修的那个问题一模一样。
        所以键名从 arq 自己的常量拼出来,并在这里钉住实际值。"""
        redis = FakeRedis(b"x")
        await worker_is_alive(redis)  # type: ignore[arg-type]
        assert redis.asked == ["arq:queue:health-check"]
        assert WORKER_HEALTH_KEY == "arq:queue:health-check"
