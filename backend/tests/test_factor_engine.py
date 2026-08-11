"""因子批量计算与落库(Task 27)——服务层 + 仓储层,用真实 Postgres 跑。

`test_kernel_matching.py` 的教训贯穿这个文件:关键断言不是"跑起来不报错",
而是拿一个能手算的场景验证数字对不对,以及**point-in-time 正确性**这条
本任务最容易悄悄出错的地方——落库的因子值不能看见 `ts` 之后才产生的数据。
"""

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import FundingRate, Kline
from app.repositories.factor import FactorRepository, FactorValueInput
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.services.factor_engine import compute_and_store_factors

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def make_instrument(symbol: str, exchange: str = "gateio") -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange=exchange, symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


def bar(i: int, close: float) -> Kline:
    p = Decimal(str(close))
    return Kline(open_time=T0 + i * HOUR, open=p, high=p, low=p, close=p, volume=Decimal(100), quote_volume=p * 100, trades=1)


class TestFactorRepository:
    async def test_upsert_then_overwrite(self, db_session: AsyncSession) -> None:
        ids = await InstrumentRepository(db_session).upsert_many([make_instrument(BTC)])
        repo = FactorRepository(db_session)

        await repo.upsert_values(
            [FactorValueInput(instrument_id=ids[BTC], factor_name="momentum_20", ts=T0, value=0.1, rank_pct=1.0)]
        )
        await repo.upsert_values(
            [FactorValueInput(instrument_id=ids[BTC], factor_name="momentum_20", ts=T0, value=0.2, rank_pct=None)]
        )

        [row] = await repo.load_series(ids[BTC], "momentum_20")
        assert row.value == 0.2, "重跑必须覆盖旧值,不是被 DO NOTHING 焊死"
        assert row.rank_pct is None

    async def test_load_cross_section_returns_only_the_requested_ts(
        self, db_session: AsyncSession
    ) -> None:
        ids = await InstrumentRepository(db_session).upsert_many([make_instrument(BTC)])
        repo = FactorRepository(db_session)
        await repo.upsert_values(
            [
                FactorValueInput(instrument_id=ids[BTC], factor_name="rsi_14", ts=T0, value=50.0, rank_pct=1.0),
                FactorValueInput(
                    instrument_id=ids[BTC], factor_name="rsi_14", ts=T0 + HOUR, value=60.0, rank_pct=1.0
                ),
            ]
        )

        rows = await repo.load_cross_section("rsi_14", T0)

        assert len(rows) == 1
        assert rows[0].value == 50.0


class TestComputeAndStoreFactors:
    async def test_computes_and_persists_for_a_two_symbol_universe(
        self, db_session: AsyncSession
    ) -> None:
        instrument_repo = InstrumentRepository(db_session)
        market_repo = MarketDataRepository(db_session)
        ids = await instrument_repo.upsert_many([make_instrument(BTC), make_instrument(ETH)])

        # BTC 涨得比 ETH 猛——动量排名 BTC 应该更高。
        for i in range(70):
            await market_repo.upsert_klines(ids[BTC], "1h", [bar(i, 100 + i)])
            await market_repo.upsert_klines(ids[ETH], "1h", [bar(i, 50 + i * 0.1)])
        ts = T0 + 69 * HOUR

        written = await compute_and_store_factors(db_session, [ids[BTC], ids[ETH]], "1h", ts)
        assert written > 0

        repo = FactorRepository(db_session)
        btc_momentum = await repo.load_series(ids[BTC], "momentum_20", start=ts, end=ts)
        eth_momentum = await repo.load_series(ids[ETH], "momentum_20", start=ts, end=ts)
        assert len(btc_momentum) == 1
        assert len(eth_momentum) == 1
        assert btc_momentum[0].rank_pct == 1.0, "涨得更猛的 BTC 动量排名应该是横截面里最高的"
        assert eth_momentum[0].rank_pct == 0.5

    async def test_point_in_time_correctness_does_not_see_data_after_ts(
        self, db_session: AsyncSession
    ) -> None:
        """**这是本文件最重要的一条断言。** 在 `ts` 之后再喂一根价格暴涨的
        K 线和一条新的资金费结算,重新算一遍——如果实现漏掉了任何一处
        `end=ts`,这条测试会因为"未来"的数据被看见而失败。
        """
        instrument_repo = InstrumentRepository(db_session)
        market_repo = MarketDataRepository(db_session)
        ids = await instrument_repo.upsert_many([make_instrument(BTC)])

        for i in range(25):
            await market_repo.upsert_klines(ids[BTC], "1h", [bar(i, 100.0)])  # 平盘,方便断言
        await market_repo.upsert_funding_rates(
            ids[BTC], [FundingRate(funding_time=T0, rate=Decimal("0.0001"), mark_price=Decimal(100))]
        )
        ts = T0 + 24 * HOUR

        # ts 之后才发生的事:价格暴涨 + 一条新的、异常大的资金费结算。
        await market_repo.upsert_klines(ids[BTC], "1h", [bar(25, 10000.0)])
        await market_repo.upsert_funding_rates(
            ids[BTC],
            [FundingRate(funding_time=T0 + 25 * HOUR, rate=Decimal("0.9"), mark_price=Decimal(10000))],
        )

        await compute_and_store_factors(db_session, [ids[BTC]], "1h", ts)

        repo = FactorRepository(db_session)
        [momentum] = await repo.load_series(ids[BTC], "momentum_20", start=ts, end=ts)
        [funding] = await repo.load_series(ids[BTC], "funding_rate_3", start=ts, end=ts)

        # 平盘 20 根之内的动量必须是 0——暴涨那根在 ts 之后,不该被看见。
        assert momentum.value == 0.0
        # 资金费率必须还是 0.0001,不能被 ts 之后那条 0.9 的异常值污染。
        assert funding.value == 0.0001

    async def test_skips_symbols_with_no_data_before_ts(self, db_session: AsyncSession) -> None:
        instrument_repo = InstrumentRepository(db_session)
        market_repo = MarketDataRepository(db_session)
        ids = await instrument_repo.upsert_many([make_instrument(BTC), make_instrument(ETH)])
        for i in range(25):
            await market_repo.upsert_klines(ids[BTC], "1h", [bar(i, 100.0 + i)])
        # ETH 完全没有行情数据。

        written = await compute_and_store_factors(db_session, [ids[BTC], ids[ETH]], "1h", T0 + 24 * HOUR)

        assert written > 0
        repo = FactorRepository(db_session)
        assert await repo.load_series(ids[ETH], "momentum_20") == []


class TestPerformanceBenchmark:
    async def test_batch_computation_over_100_instruments_completes_in_reasonable_time(
        self, db_session: AsyncSession
    ) -> None:
        """验收标准要求"记录基准耗时",不是卡一个硬性阈值(测试机性能差异
        很大)——这里打印实测耗时,只对"离谱地慢"(> 30s)设一个宽松上限,
        真正的性能判断留给运行这条测试的人看输出。
        """
        instrument_repo = InstrumentRepository(db_session)
        market_repo = MarketDataRepository(db_session)

        symbols = [f"SYM{i}/USDT:USDT" for i in range(100)]
        instruments = [make_instrument(s) for s in symbols]
        ids = await instrument_repo.upsert_many(instruments)

        for symbol in symbols:
            klines = [bar(i, 100.0 + i * 0.5) for i in range(70)]
            await market_repo.upsert_klines(ids[symbol], "1h", klines)

        ts = T0 + 69 * HOUR
        started = time.monotonic()
        written = await compute_and_store_factors(db_session, list(ids.values()), "1h", ts)
        elapsed = time.monotonic() - started

        print(f"\n因子批量计算基准:100 个标的,{written} 行,耗时 {elapsed:.2f}s")
        assert written > 0
        assert elapsed < 30, f"100 个标的的批量计算耗时 {elapsed:.2f}s,明显超出可接受范围"
