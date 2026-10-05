"""`close_all_positions` 对 `place_order` 结果的处理(纯单元,不碰数据库)。

紧急平仓只在出事时才会被调用,所以"没平掉却报告已平"是最糟的失败方式。
"""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from app.domain.enums import OrderSide
from app.engine.orders import Rejection
from app.services.emergency import close_all_positions
from app.services.paper_engine import PlaceOrderResult, PositionView

NOW = datetime(2026, 8, 17, tzinfo=UTC)


def _view(symbol: str, qty: str) -> PositionView:
    return PositionView(
        symbol=symbol, qty=Decimal(qty), entry_price=Decimal(100), mark_price=Decimal(100),
        leverage=1, isolated_margin=Decimal(0), unrealized_pnl=Decimal(0),
        liquidation_price=None, margin_ratio=None,
    )


class _FakeEngine:
    def __init__(self, positions: list[PositionView], results: dict[str, PlaceOrderResult]) -> None:
        self._positions = positions
        self._results = results
        self.account_row = SimpleNamespace(exchange="gateio")
        self.placed: list[dict] = []

    async def pending_orders(self) -> list:
        return []

    async def positions(self) -> list[PositionView]:
        return self._positions

    async def place_order(self, **kwargs) -> PlaceOrderResult:
        self.placed.append(kwargs)
        return self._results[kwargs["symbol"]]


async def test_rejected_close_order_is_reported_as_failed_not_closed() -> None:
    engine = _FakeEngine(
        [_view("BTC/USDT:USDT", "1"), _view("ETH/USDT:USDT", "2")],
        {
            "BTC/USDT:USDT": PlaceOrderResult(accepted=True, order_id=1),
            "ETH/USDT:USDT": PlaceOrderResult(
                accepted=False, order_id=2, rejection=Rejection("exchange_rejected", "min size")
            ),
        },
    )

    result = await close_all_positions(engine, ts=NOW)  # type: ignore[arg-type]

    assert [c["symbol"] for c in result.closed] == ["BTC/USDT:USDT"]
    assert result.failed == [{"symbol": "ETH/USDT:USDT", "error": "min size"}]
    assert result.fully_flat is False


async def test_submission_unknown_close_order_is_not_reported_as_closed() -> None:
    engine = _FakeEngine(
        [_view("BTC/USDT:USDT", "1")],
        {
            "BTC/USDT:USDT": PlaceOrderResult(
                accepted=False, order_id=1, rejection=Rejection("submission_unknown", "需要人工核实")
            )
        },
    )

    result = await close_all_positions(engine, ts=NOW)  # type: ignore[arg-type]

    assert result.closed == []
    assert result.fully_flat is False


async def test_short_position_is_closed_with_a_buy() -> None:
    engine = _FakeEngine(
        [_view("BTC/USDT:USDT", "-0.5")],
        {"BTC/USDT:USDT": PlaceOrderResult(accepted=True, order_id=1)},
    )

    await close_all_positions(engine, ts=NOW)  # type: ignore[arg-type]

    assert engine.placed[0]["side"] is OrderSide.BUY
    assert engine.placed[0]["qty"] == Decimal("0.5")
    assert engine.placed[0]["reduce_only"] is True
