"""`InstrumentRepository.get_by_ids`(代码审查发现,2026-08-11)。

`PaperTradingEngine.create()` 曾经对每个持有的合约单独调 `get_by_id`——
每次内部还要再查一次档位表,相当于 2N 条查询,持仓越多的账户越明显,
`GET /accounts` 遍历账户列表时会把这个 N+1 再乘一层账户数。这里只测
批量方法本身:结果要和逐个调 `get_by_id` 完全一致(含档位),不存在的
id 要被无声跳过而不是报错。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument, MarginTier
from app.repositories.instrument import InstrumentRepository

T0 = datetime(2026, 1, 1, tzinfo=UTC)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def make_instrument(symbol: str, *, max_leverage: int = 100) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange="gateio", symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=max_leverage,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - timedelta(days=365), delisted_at=None,
    )


def make_tiers() -> list[MarginTier]:
    return [
        MarginTier(
            notional_floor=Decimal(0), notional_cap=Decimal(50_000_000),
            maintenance_margin_rate=Decimal("0.005"), maintenance_amount=Decimal(0),
            max_leverage=100,
        )
    ]


class TestGetByIds:
    async def test_matches_individual_get_by_id_calls_including_tiers(
        self, db_session: AsyncSession
    ) -> None:
        repo = InstrumentRepository(db_session)
        ids = await repo.upsert_many([make_instrument(BTC), make_instrument(ETH, max_leverage=50)])
        await repo.upsert_margin_tiers(ids[BTC], make_tiers())
        await repo.upsert_margin_tiers(ids[ETH], make_tiers())

        batched = await repo.get_by_ids([ids[BTC], ids[ETH]])

        assert set(batched) == {ids[BTC], ids[ETH]}
        for instrument_id, symbol in [(ids[BTC], BTC), (ids[ETH], ETH)]:
            individual = await repo.get_by_id(instrument_id)
            assert individual is not None
            batched_instrument = batched[instrument_id]
            assert batched_instrument.symbol == symbol == individual.symbol
            assert batched_instrument.max_leverage == individual.max_leverage
            assert batched_instrument.margin_tiers == individual.margin_tiers
            assert len(batched_instrument.margin_tiers) == 1

    async def test_unknown_ids_are_silently_absent(self, db_session: AsyncSession) -> None:
        repo = InstrumentRepository(db_session)
        ids = await repo.upsert_many([make_instrument(BTC)])

        result = await repo.get_by_ids([ids[BTC], 999_999])

        assert set(result) == {ids[BTC]}

    async def test_empty_input_returns_empty_dict_without_querying(
        self, db_session: AsyncSession
    ) -> None:
        repo = InstrumentRepository(db_session)
        assert await repo.get_by_ids([]) == {}
