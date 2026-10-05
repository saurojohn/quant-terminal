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


class TestTheLivenessSignalOutpacesTheHealthcheck:
    """arq 写存活键的周期必须**明显快于** compose 轮询它的周期。

    **这一条钉的是一个数量级关系,不是一个具体数字。** arq 的
    `health_check_interval` 默认 3600 秒、键 TTL 只有 `interval + 1`,而
    `docker-compose.yml` 里 worker 的健康检查是每 30 秒轮询、retries 3 ——
    刷新周期是轮询周期的 120 倍,任何一次写入延迟都会换来最长一小时的假死
    报告。实测遇到过:worker 每 30 秒在正常跑 cron,容器却报 unhealthy,
    而那个键根本不存在。

    `worker_health.py` 这个模块存在的理由,就是镜像里那条 HTTP 健康检查对
    worker 从构造上永远失败。**换来的替代品如果自己也报不准,等于没换** ——
    所以这个关系值得被钉住,而不是靠一句注释。
    """

    def test_arq_refreshes_faster_than_compose_polls(self) -> None:
        from app.worker import WorkerSettings

        compose_poll_seconds = 30  # docker-compose.yml: worker.healthcheck.interval
        assert WorkerSettings.health_check_interval <= compose_poll_seconds, (
            "存活键的刷新周期不能慢于健康检查的轮询周期,否则「键不在」不再等于"
            f"「worker 不在」;当前 {WorkerSettings.health_check_interval}s "
            f"vs 轮询 {compose_poll_seconds}s"
        )

    def test_it_is_not_left_at_the_arq_default(self) -> None:
        """默认值(3600)本身就是这个 bug —— 显式钉住"没有回退到默认"。"""
        from app.worker import WorkerSettings

        assert WorkerSettings.health_check_interval != 3600
