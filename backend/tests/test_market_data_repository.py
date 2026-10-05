"""`MarketDataRepository` 的 `end` 边界(Task 27 补的)。

`load_klines` 一直都有 `end`;`load_funding_rates`/`load_open_interest`
在写因子引擎时才发现缺了同一个参数——不加的话,"计算 T 时刻的因子值"
这件事在数据层面就没法不看见 T 之后才产生的资金费/持仓量记录,是比策略
逻辑里的未来函数更隐蔽的一种。这里只测新加的 `end` 行为本身。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import FundingRate, Kline, OpenInterestPoint
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def make_instrument() -> Instrument:
    return Instrument(
        id=0, exchange="gateio", symbol=BTC, raw_symbol="BTC_USDT",
        contract_type=ContractType.LINEAR_PERP, base="BTC", quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


async def _seed_instrument(session: AsyncSession) -> int:
    ids = await InstrumentRepository(session).upsert_many([make_instrument()])
    return ids[BTC]


class TestLoadFundingRatesEnd:
    async def test_excludes_records_after_end(self, db_session: AsyncSession) -> None:
        instrument_id = await _seed_instrument(db_session)
        repo = MarketDataRepository(db_session)
        await repo.upsert_funding_rates(
            instrument_id,
            [
                FundingRate(funding_time=T0, rate=Decimal("0.0001"), mark_price=Decimal(100)),
                FundingRate(funding_time=T0 + 8 * HOUR, rate=Decimal("0.0002"), mark_price=Decimal(100)),
                FundingRate(funding_time=T0 + 16 * HOUR, rate=Decimal("0.0003"), mark_price=Decimal(100)),
            ],
        )

        result = await repo.load_funding_rates(instrument_id, end=T0 + 8 * HOUR)

        assert [r.funding_time for r in result] == [T0, T0 + 8 * HOUR]

    async def test_end_is_inclusive(self, db_session: AsyncSession) -> None:
        """`end` 当刻的记录必须包含在内——这是"T 时刻已知"的定义,不是
        "T 时刻之前"。"""
        instrument_id = await _seed_instrument(db_session)
        repo = MarketDataRepository(db_session)
        await repo.upsert_funding_rates(
            instrument_id, [FundingRate(funding_time=T0, rate=Decimal("0.0001"), mark_price=Decimal(100))]
        )

        result = await repo.load_funding_rates(instrument_id, end=T0)

        assert len(result) == 1

    async def test_combines_with_limit_to_take_the_latest_within_the_bound(
        self, db_session: AsyncSession
    ) -> None:
        instrument_id = await _seed_instrument(db_session)
        repo = MarketDataRepository(db_session)
        await repo.upsert_funding_rates(
            instrument_id,
            [
                FundingRate(funding_time=T0 + i * HOUR, rate=Decimal(f"0.000{i}"), mark_price=Decimal(100))
                for i in range(5)
            ],
        )

        # end 卡在第 3 条(index 3)——即使 limit=2,也不该看到 index 4 那条。
        result = await repo.load_funding_rates(instrument_id, end=T0 + 3 * HOUR, limit=2)

        assert [r.funding_time for r in result] == [T0 + 2 * HOUR, T0 + 3 * HOUR]


class TestLoadOpenInterestEnd:
    async def test_excludes_records_after_end(self, db_session: AsyncSession) -> None:
        instrument_id = await _seed_instrument(db_session)
        repo = MarketDataRepository(db_session)
        await repo.upsert_open_interest(
            instrument_id,
            [
                OpenInterestPoint(ts=T0, oi=Decimal(1000)),
                OpenInterestPoint(ts=T0 + HOUR, oi=Decimal(1100)),
                OpenInterestPoint(ts=T0 + 2 * HOUR, oi=Decimal(1200)),
            ],
        )

        result = await repo.load_open_interest(instrument_id, end=T0 + HOUR)

        assert [p.ts for p in result] == [T0, T0 + HOUR]


class TestBatchLoadersMatchTheSingleOnes:
    """批量版本(`*_for`)与单标的版本必须给出**逐条相同**的结果。

    批量化是为了省往返(因子引擎此前逐标的 4 次串行 await,20 个标的
    569ms → 161ms),**不能顺带改变语义**。

    最要命的是 `end`:漏掉它就是一条数据层面的未来函数——计算 T 时刻的
    因子值时读到了 T 之后的数据,而因子值看着完全正常,查不出来。
    这一组存在的首要理由就是钉住它。
    """

    async def _seed_two(self, session: AsyncSession) -> tuple[int, int]:
        repo = InstrumentRepository(session)
        first = make_instrument()
        second = Instrument(**{**first.__dict__, "symbol": "ETH/USDT:USDT", "raw_symbol": "ETH_USDT"})
        ids = await repo.upsert_many([first, second])
        await session.commit()

        market = MarketDataRepository(session)
        for symbol, base in [(BTC, 60000), ("ETH/USDT:USDT", 3000)]:
            await market.upsert_klines(
                ids[symbol], "1h",
                [
                    Kline(
                        open_time=T0 + i * HOUR,
                        open=Decimal(base + i), high=Decimal(base + i),
                        low=Decimal(base + i), close=Decimal(base + i),
                        volume=Decimal(1), quote_volume=Decimal(10), trades=1,
                    )
                    for i in range(10)
                ],
            )
            await market.upsert_funding_rates(
                ids[symbol],
                [
                    FundingRate(funding_time=T0 + i * HOUR, rate=Decimal("0.0001"),
                                mark_price=Decimal(base))
                    for i in range(10)
                ],
            )
            await market.upsert_open_interest(
                ids[symbol],
                [
                    OpenInterestPoint(ts=T0 + i * HOUR, oi=Decimal(100 + i),
                                      oi_value=Decimal(1000 + i))
                    for i in range(10)
                ],
            )
        await session.commit()
        return ids[BTC], ids["ETH/USDT:USDT"]

    async def test_klines_batch_matches_single_including_end(
        self, db_session: AsyncSession
    ) -> None:
        btc, eth = await self._seed_two(db_session)
        repo = MarketDataRepository(db_session)
        cutoff = T0 + 4 * HOUR

        batch = await repo.load_klines_for([btc, eth], "1h", 3, end=cutoff)
        for instrument_id in (btc, eth):
            single = await repo.load_klines(instrument_id, "1h", end=cutoff, limit=3)
            assert batch[instrument_id] == single

    async def test_funding_batch_matches_single_including_end(
        self, db_session: AsyncSession
    ) -> None:
        btc, eth = await self._seed_two(db_session)
        repo = MarketDataRepository(db_session)
        cutoff = T0 + 4 * HOUR

        batch = await repo.load_funding_rates_for([btc, eth], 3, end=cutoff)
        for instrument_id in (btc, eth):
            single = await repo.load_funding_rates(instrument_id, end=cutoff, limit=3)
            assert batch[instrument_id] == single

    async def test_open_interest_batch_matches_single_including_end(
        self, db_session: AsyncSession
    ) -> None:
        btc, eth = await self._seed_two(db_session)
        repo = MarketDataRepository(db_session)
        cutoff = T0 + 4 * HOUR

        batch = await repo.load_open_interest_for([btc, eth], 3, end=cutoff)
        for instrument_id in (btc, eth):
            single = await repo.load_open_interest(instrument_id, end=cutoff, limit=3)
            assert batch[instrument_id] == single

    async def test_nothing_after_end_leaks_through(self, db_session: AsyncSession) -> None:
        """**直接钉住未来函数本身。** 上面三条比的是"和单点一致",万一两边
        同时漏了 `end`,它们仍然一致。这条独立地断言:结果里不能有 `end`
        之后的任何一条。"""
        btc, eth = await self._seed_two(db_session)
        repo = MarketDataRepository(db_session)
        cutoff = T0 + 4 * HOUR

        klines = await repo.load_klines_for([btc, eth], "1h", 100, end=cutoff)
        funding = await repo.load_funding_rates_for([btc, eth], 100, end=cutoff)
        oi = await repo.load_open_interest_for([btc, eth], 100, end=cutoff)

        for instrument_id in (btc, eth):
            assert klines[instrument_id], "构造有误:应当有数据"
            assert max(k.open_time for k in klines[instrument_id]) <= cutoff
            assert max(f.funding_time for f in funding[instrument_id]) <= cutoff
            assert max(p.ts for p in oi[instrument_id]) <= cutoff

    async def test_end_none_reads_everything(self, db_session: AsyncSession) -> None:
        btc, _ = await self._seed_two(db_session)
        repo = MarketDataRepository(db_session)
        assert len(await repo.load_klines_for([btc], "1h", 100)) == 1
        assert len((await repo.load_klines_for([btc], "1h", 100))[btc]) == 10

    async def test_duplicate_instrument_ids_do_not_duplicate_the_series(
        self, db_session: AsyncSession
    ) -> None:
        """**重复的 instrument_id 不能让序列被追加两遍。**

        `unnest(ARRAY[...])` 会为重复的 id 各跑一次 LATERAL,结果按 id 归并
        时就会把同一段序列 append 两次——而且 reverse 之后顺序也不再是升序。
        单标的版本一次只查一个,不存在这个行为,批量必须与它逐条等价。

        调用方确实可能传进重复项:`compute_and_store_factors` 的
        `instrument_ids` 来自上游标的池解析,并不保证唯一。
        """
        btc, _ = await self._seed_two(db_session)
        repo = MarketDataRepository(db_session)

        once = await repo.load_klines_for([btc], "1h", 5)
        twice = await repo.load_klines_for([btc, btc, btc], "1h", 5)
        assert twice[btc] == once[btc]

        funding_twice = await repo.load_funding_rates_for([btc, btc], 5)
        assert funding_twice[btc] == (await repo.load_funding_rates_for([btc], 5))[btc]

        oi_twice = await repo.load_open_interest_for([btc, btc], 5)
        assert oi_twice[btc] == (await repo.load_open_interest_for([btc], 5))[btc]
