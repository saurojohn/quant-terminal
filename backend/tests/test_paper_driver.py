"""模拟盘实时驱动(Task 23)。

`PaperTradingDriver` 的逻辑(过滤/路由/去重)与 `PaperTradingEngine` 的
业务规则(保证金/撮合/强平)分开测——引擎已经在 `test_paper_engine.py`
里用真实数据库验证过,这里只关心驱动自己的那部分:一条 Redis 广播该不该
转发、转发到哪个方法,以及资金费每个结算槽位只结一次。

`TestRealRedisWiring` 例外:那一组是驱动**真正**订阅、真正收到广播的
端到端验证,与 `test_market_ws.py` 同一个理由——订阅/路由这类"接线对不对"
的问题,只有接上真实 Redis 才测得出来。
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import get_settings
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import FundingRate
from app.services.paper_driver import PaperTradingDriver, last_settlement_slot
from app.services.realtime import mark_price_channel, trade_channel

T0 = datetime(2026, 1, 1, tzinfo=UTC)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def instrument(symbol: str = BTC, exchange: str = "gateio", funding_interval_hours: int = 8) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=1, exchange=exchange, symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[],
        funding_interval_hours=funding_interval_hours, status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365), delisted_at=None,
    )


@dataclass
class FakeEngine:
    """只记录调用,不做任何真实计算——驱动测试只关心"该不该调、调了什么"。"""

    watched: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    instruments: dict[str, Instrument] = field(default_factory=dict)
    marks: dict[str, Decimal] = field(default_factory=dict)
    positions: frozenset[str] = field(default_factory=frozenset)

    mark_calls: list[tuple[str, Decimal, datetime]] = field(default_factory=list)
    trade_calls: list[tuple[str, Decimal, datetime]] = field(default_factory=list)
    funding_calls: list[tuple[str, Decimal, Decimal, datetime]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.account = SimpleNamespace(positions=dict.fromkeys(self.positions))

    def watched_pairs(self) -> frozenset[tuple[str, str]]:
        return self.watched

    def instrument_for(self, symbol: str) -> Instrument | None:
        return self.instruments.get(symbol)

    def mark_price(self, symbol: str) -> Decimal | None:
        return self.marks.get(symbol)

    async def on_mark_price(self, symbol: str, price: Decimal, ts: datetime) -> None:
        self.mark_calls.append((symbol, price, ts))
        self.marks[symbol] = price

    async def on_trade(self, symbol: str, price: Decimal, ts: datetime) -> None:
        self.trade_calls.append((symbol, price, ts))

    async def on_funding(self, symbol: str, rate: Decimal, mark: Decimal, ts: datetime) -> None:
        self.funding_calls.append((symbol, rate, mark, ts))


class FakeAdapter:
    def __init__(self, rates_by_symbol: dict[str, list[FundingRate]] | None = None) -> None:
        self.rates_by_symbol = rates_by_symbol or {}
        self.calls: list[str] = []

    async def fetch_funding_history(
        self, symbol: str, since: datetime | None = None, limit: int | None = None
    ) -> list[FundingRate]:
        self.calls.append(symbol)
        return self.rates_by_symbol.get(symbol, [])


class TestLastSettlementSlot:
    def test_returns_the_most_recent_aligned_slot_not_in_the_future(self) -> None:
        now = datetime(2026, 1, 1, 10, 30, tzinfo=UTC)  # 8h 周期:00/08/16/24
        assert last_settlement_slot(8, now) == datetime(2026, 1, 1, 8, tzinfo=UTC)

    def test_exactly_on_a_slot_boundary_returns_that_slot(self) -> None:
        now = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
        assert last_settlement_slot(8, now) == now

    def test_respects_a_non_default_interval(self) -> None:
        now = datetime(2026, 1, 1, 5, 59, tzinfo=UTC)  # 4h 周期:0/4/8/...
        assert last_settlement_slot(4, now) == datetime(2026, 1, 1, 4, tzinfo=UTC)


class TestHandleMarketMessage:
    async def test_mark_price_message_routes_to_on_mark_price(self) -> None:
        engine = FakeEngine(watched=frozenset({("gateio", BTC)}))
        driver = PaperTradingDriver(engine, redis=object(), adapter=object())  # type: ignore[arg-type]

        payload = json.dumps({"exchange": "gateio", "symbol": BTC, "mark_price": "60000", "ts": T0.isoformat()})
        await driver._handle_market_message(mark_price_channel(), payload, engine.watched_pairs())

        assert engine.mark_calls == [(BTC, Decimal(60000), T0)]
        assert engine.trade_calls == []

    async def test_trade_message_routes_to_on_trade(self) -> None:
        engine = FakeEngine(watched=frozenset({("gateio", BTC)}))
        driver = PaperTradingDriver(engine, redis=object(), adapter=object())  # type: ignore[arg-type]

        payload = json.dumps({"exchange": "gateio", "symbol": BTC, "price": "60050", "qty": "1", "ts": T0.isoformat()})
        await driver._handle_market_message(trade_channel(), payload, engine.watched_pairs())

        assert engine.trade_calls == [(BTC, Decimal(60050), T0)]

    async def test_unwatched_pair_is_ignored(self) -> None:
        """广播频道混着全市场所有合约——引擎不认识的那些必须被过滤掉,
        不能原样转发进去(引擎里根本没有它的 InstrumentSpec)。"""
        engine = FakeEngine(watched=frozenset({("gateio", BTC)}))
        driver = PaperTradingDriver(engine, redis=object(), adapter=object())  # type: ignore[arg-type]

        payload = json.dumps({"exchange": "gateio", "symbol": ETH, "mark_price": "3000", "ts": T0.isoformat()})
        await driver._handle_market_message(mark_price_channel(), payload, engine.watched_pairs())

        assert engine.mark_calls == []

    async def test_same_symbol_on_a_different_exchange_is_ignored(self) -> None:
        """光比 symbol 不够——不同交易所可能有同名合约,过滤必须连交易所一起比。"""
        engine = FakeEngine(watched=frozenset({("gateio", BTC)}))
        driver = PaperTradingDriver(engine, redis=object(), adapter=object())  # type: ignore[arg-type]

        payload = json.dumps({"exchange": "binance", "symbol": BTC, "mark_price": "60000", "ts": T0.isoformat()})
        await driver._handle_market_message(mark_price_channel(), payload, engine.watched_pairs())

        assert engine.mark_calls == []

    async def test_raises_a_clear_error_for_non_string_messages_instead_of_silently_dropping_them(
        self,
    ) -> None:
        """真实踩过的坑:Redis 客户端忘了开 `decode_responses=True` 时,
        pubsub 消息的 channel/data 是 bytes,字符串比较永远比不中——驱动会
        看起来正常运行、实际上永远什么都不处理,而且没有任何报错。这里要求
        它必须炸得明明白白,而不是安安静静地什么也不干。
        """
        engine = FakeEngine(watched=frozenset({("gateio", BTC)}))
        driver = PaperTradingDriver(engine, redis=object(), adapter=object())  # type: ignore[arg-type]

        raw_bytes = json.dumps(
            {"exchange": "gateio", "symbol": BTC, "mark_price": "60000", "ts": T0.isoformat()}
        ).encode()
        with pytest.raises(TypeError, match="decode_responses"):
            await driver._handle_market_message(
                mark_price_channel().encode(), raw_bytes, engine.watched_pairs()  # type: ignore[arg-type]
            )


class TestFundingSettlement:
    async def test_settles_once_the_slot_is_reached_using_the_real_fetched_rate(self) -> None:
        engine = FakeEngine(
            instruments={BTC: instrument(BTC, funding_interval_hours=8)},
            marks={BTC: Decimal(60000)},
            positions=frozenset({BTC}),
        )
        adapter = FakeAdapter({BTC: [FundingRate(funding_time=T0, rate=Decimal("0.0007"))]})
        driver = PaperTradingDriver(engine, redis=object(), adapter=adapter)  # type: ignore[arg-type]

        await driver._check_funding_settlements()

        assert engine.funding_calls
        symbol, rate, mark, _ts = engine.funding_calls[0]
        assert symbol == BTC and rate == Decimal("0.0007") and mark == Decimal(60000)
        assert adapter.calls == [BTC], "必须真的去交易所要费率,不能猜或用陈旧值顶替"

    async def test_rechecks_liquidation_after_settling_funding(self) -> None:
        """Task 14 的顺序陷阱:资金费结算完必须补一次标记价驱动的强平判定。"""
        engine = FakeEngine(
            instruments={BTC: instrument(BTC)}, marks={BTC: Decimal(60000)}, positions=frozenset({BTC}),
        )
        adapter = FakeAdapter({BTC: [FundingRate(funding_time=T0, rate=Decimal("0.0007"))]})
        driver = PaperTradingDriver(engine, redis=object(), adapter=adapter)  # type: ignore[arg-type]

        await driver._check_funding_settlements()

        assert engine.mark_calls, "结算完必须补调一次 on_mark_price 重新检查强平"

    async def test_does_not_resettle_the_same_slot_twice(self) -> None:
        engine = FakeEngine(
            instruments={BTC: instrument(BTC)}, marks={BTC: Decimal(60000)}, positions=frozenset({BTC}),
        )
        adapter = FakeAdapter({BTC: [FundingRate(funding_time=T0, rate=Decimal("0.0007"))]})
        driver = PaperTradingDriver(engine, redis=object(), adapter=adapter)  # type: ignore[arg-type]

        await driver._check_funding_settlements()
        await driver._check_funding_settlements()

        assert len(engine.funding_calls) == 1, "同一个结算槽位不该被结算两次"
        assert len(adapter.calls) == 1

    async def test_skips_a_symbol_with_no_mark_price_yet(self) -> None:
        """还没收到过标记价就没法结算——不能瞎猜一个价格出来记账。"""
        engine = FakeEngine(instruments={BTC: instrument(BTC)}, marks={}, positions=frozenset({BTC}))
        adapter = FakeAdapter({BTC: [FundingRate(funding_time=T0, rate=Decimal("0.0007"))]})
        driver = PaperTradingDriver(engine, redis=object(), adapter=adapter)  # type: ignore[arg-type]

        await driver._check_funding_settlements()

        assert engine.funding_calls == []
        assert adapter.calls == [], "没有标记价就不该白跑一趟去交易所要费率"

    async def test_a_failed_fetch_does_not_crash_the_scheduler(self) -> None:
        class FailingAdapter:
            async def fetch_funding_history(
                self, symbol: str, since: datetime | None = None, limit: int | None = None
            ) -> list[FundingRate]:
                raise RuntimeError("网络炸了")

        engine = FakeEngine(
            instruments={BTC: instrument(BTC)}, marks={BTC: Decimal(60000)}, positions=frozenset({BTC}),
        )
        driver = PaperTradingDriver(engine, redis=object(), adapter=FailingAdapter())  # type: ignore[arg-type]

        await driver._check_funding_settlements()  # 不该抛异常
        assert engine.funding_calls == []

    async def test_symbol_with_no_data_yet_is_untouched(self) -> None:
        adapter = FakeAdapter({BTC: [FundingRate(funding_time=T0, rate=Decimal("0.0007"))]})
        engine = FakeEngine(instruments={}, marks={}, positions=frozenset({BTC}))
        driver = PaperTradingDriver(engine, redis=object(), adapter=adapter)  # type: ignore[arg-type]

        await driver._check_funding_settlements()
        assert adapter.calls == []


@pytest.fixture
async def real_redis() -> Any:
    import redis.asyncio as aioredis

    settings = get_settings()
    # decode_responses=True——与 app/redis_client.py::get_redis() 的配置一致。
    # 没有它,pubsub 消息里的 channel/data 是 bytes,`_handle_market_message`
    # 按 str 比较 channel 永远比不中,消息会被无声地丢在原地。
    client: aioredis.Redis = aioredis.from_url(  # type: ignore[no-untyped-call]
        settings.redis_url, decode_responses=True
    )
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001 —— 探测失败即跳过,原因原样带出
        pytest.skip(f"Redis 不可用:{exc}")
    yield client
    await client.aclose()


async def _until(
    condition: Callable[[], bool],
    *,
    publish: Callable[[], Awaitable[Any]] | None = None,
    timeout: float = 10.0,
    poll: float = 0.02,
) -> None:
    """轮询到 `condition()` 为真;每轮可选地重发一次消息。

    **超时给到 10 秒是刻意的宽松。** 它不是"期望要等这么久",而是"慢到这个
    程度一定是真出问题了"——正常情况下第一两轮就返回。把它压到接近实测耗时
    (比如 0.5 秒)等于把负载波动重新变成假失败,那正是这个改动要消除的东西。
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if publish is not None:
            await publish()
        await asyncio.sleep(poll)
        if condition():
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"等待 {timeout}s 后条件仍未成立")


class TestRealRedisWiring:
    """真正订阅、真正收广播——`market_stream` 那条 WS 已经用同样的理由
    (`test_market_ws.py`)做过一次真机验证,这里是模拟盘驱动那一份。
    """

    async def test_a_published_mark_price_reaches_the_engine(self, real_redis: Any) -> None:
        """**不用固定时长的 sleep 等,轮询到条件成立为止。**

        这条测试原先是 `sleep(0.2)` 等订阅建立、`sleep(0.3)` 等消息投递。
        实测在机器有负载时(后台跑着实时行情采集容器,整套测试耗时从 98s
        涨到 198s)这两个窗口就不够了,断言拿到空的 `mark_calls` —— 而失败
        信息看起来完全像"消息没送到引擎"这个功能缺陷。

        固定 sleep 在快的机器上浪费时间、在慢的机器上不够用,两头都不对;
        轮询到条件成立(带一个宽松的总超时)才是既快又稳的写法。
        """
        engine = FakeEngine(watched=frozenset({("gateio", BTC)}))
        driver = PaperTradingDriver(engine, redis=real_redis, adapter=object())  # type: ignore[arg-type]
        stop = asyncio.Event()

        run_task = asyncio.create_task(driver.run(stop))
        payload = json.dumps(
            {"exchange": "gateio", "symbol": BTC, "mark_price": "61234.5", "ts": T0.isoformat()}
        )
        try:
            # 订阅建立之前发出去的消息会被丢掉(pub/sub 没有回放),所以这里
            # 反复发,直到引擎确实收到为止 —— 而不是赌一次"应该已经订上了"。
            await _until(lambda: bool(engine.mark_calls), publish=lambda: real_redis.publish(
                mark_price_channel(), payload
            ))
        finally:
            stop.set()
            await run_task

        # **断言必须容忍重复。** 上面为了不赌"订阅已经建好"而反复发同一条消息,
        # 订阅一旦建立,还没来得及被条件判断拦下的那几条会一起送达 —— 收到
        # 两条一模一样的消息是这个写法的正常结果,不是缺陷。要验的是"送达的
        # 内容对不对",不是"恰好送达一条"。
        assert engine.mark_calls, "引擎一条标记价都没收到"
        assert set(engine.mark_calls) == {(BTC, Decimal("61234.5"), T0)}
