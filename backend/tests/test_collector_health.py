"""采集器行情流的存活判据(`services/collector_health.py`)。

判据的两个方向都要守住:**流断了要报出来**,而**冷门合约暂时没成交不算故障**
—— 后者误报的代价是健康检查天天在叫,叫到没人看,那比没有检查更糟。
"""

from datetime import UTC, datetime, timedelta

from app.services.collector_health import MAX_FEED_AGE, feed_is_fresh
from app.services.realtime import LAST_TRADE_KEY

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


class FakeRedis:
    def __init__(self, ts_by_symbol: dict[str, str]) -> None:
        self._data = {
            LAST_TRADE_KEY.format(exchange="gateio", symbol=s): ts
            for s, ts in ts_by_symbol.items()
        }

    async def hget(self, key: str, field: str) -> bytes | None:
        value = self._data.get(key)
        return None if value is None else value.encode()


async def check(ts_by_symbol: dict[str, str], symbols: list[str]) -> bool:
    return await feed_is_fresh(
        FakeRedis(ts_by_symbol),  # type: ignore[arg-type]
        "gateio", symbols, now=NOW,
    )


class TestFreshFeed:
    async def test_a_recent_trade_on_any_symbol_is_enough(self) -> None:
        """**判据是"至少一个"合约新鲜,不是"每个都新鲜"。** 冷门合约几分钟
        没成交是正常的,要求全部新鲜会把正常状态误判成故障。"""
        fresh = (NOW - timedelta(seconds=30)).isoformat()
        stale = (NOW - timedelta(hours=5)).isoformat()
        assert await check(
            {"BTC/USDT:USDT": fresh, "ZEC/USDT:USDT": stale},
            ["BTC/USDT:USDT", "ZEC/USDT:USDT"],
        )

    async def test_everything_stale_means_the_feed_is_down(self) -> None:
        stale = (NOW - MAX_FEED_AGE - timedelta(minutes=1)).isoformat()
        assert not await check(
            {"BTC/USDT:USDT": stale, "ETH/USDT:USDT": stale},
            ["BTC/USDT:USDT", "ETH/USDT:USDT"],
        )

    async def test_naive_timestamps_are_treated_as_utc(self) -> None:
        # 采集器写的是带时区的 ISO 串,但真要碰上不带时区的,当成 UTC 比
        # 抛异常好——健康检查因为格式问题崩掉,等于没有健康检查。
        naive = (NOW - timedelta(seconds=10)).replace(tzinfo=None).isoformat()
        assert await check({"BTC/USDT:USDT": naive}, ["BTC/USDT:USDT"])


class TestFailClosed:
    """拿不准一律判不健康 —— 与 `live_health` 同一条原则。"""

    async def test_no_key_at_all_is_unhealthy(self) -> None:
        assert not await check({}, ["BTC/USDT:USDT"])

    async def test_an_unparseable_timestamp_is_unhealthy(self) -> None:
        assert not await check({"BTC/USDT:USDT": "not-a-timestamp"}, ["BTC/USDT:USDT"])

    async def test_an_empty_symbol_list_is_unhealthy(self) -> None:
        """一个合约都没订阅,说明配置就是错的,不能报健康。"""
        assert not await check({"BTC/USDT:USDT": NOW.isoformat()}, [])
