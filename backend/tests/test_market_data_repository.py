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
from app.domain.market_data import FundingRate, OpenInterestPoint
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
