"""模拟盘实时自动调仓的核心 tick 逻辑(Phase D)——用真实训练出来的模型、
真实账户、真实(或真实连接的)Redis 标记价跑一遍完整链路,不是断言"函数
被调用过"。

真实 Redis 用与 `test_paper_driver.py::real_redis` 同一个 fixture 模式:
ping 不通就跳过,不在 CI/开发机没起 Redis 时把这类测试变成假阳性通过。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.auto_trading as auto_trading_module
from app.backtest.engine import market_order
from app.backtest.rebalancer import RebalancePlan
from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
)
from app.domain.instruments import Instrument
from app.domain.market_data import Kline
from app.engine.orders import Order as DomainOrder
from app.engine.orders import Rejection
from app.models.ml import MLAlgorithm
from app.repositories.auto_trade import AutoTradeRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.trading import TradingRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from app.services.auto_trading import (
    AutoTradingSkipped,
    is_due,
    rank_targets,
    run_auto_trading_tick,
)
from app.worker import _execute_training
from tests.conftest import seed_last_trade

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
EXCHANGE = "gateio"
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
SOL = "SOL/USDT:USDT"

MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


@pytest.fixture(autouse=True)
def _isolated_artifact_dir(tmp_path, monkeypatch):
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("MODEL_ARTIFACT_DIR", str(tmp_path / "ml_models"))
    yield
    get_settings.cache_clear()


@pytest.fixture
async def real_redis() -> Any:
    import redis.asyncio as aioredis

    from app.config import get_settings

    settings = get_settings()
    client: aioredis.Redis = aioredis.from_url(  # type: ignore[no-untyped-call]
        settings.redis_url, decode_responses=True
    )
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis 不可用:{exc}")
    yield client
    await client.aclose()


def make_instrument(symbol: str) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange=EXCHANGE, symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.01"), qty_step=Decimal("0.001"), min_qty=Decimal("0.001"),
        min_notional=Decimal(0), contract_size=Decimal(1), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


def bar(i: int, close: float) -> Kline:
    p = Decimal(str(round(close, 4)))
    return Kline(
        open_time=T0 + i * HOUR, open=p, high=p, low=p, close=p,
        volume=Decimal(100), quote_volume=p * 100, trades=1,
    )


async def _seed_three_symbols(session: AsyncSession, n_bars: int = 120) -> dict[str, int]:
    ids = await InstrumentRepository(session).upsert_many(
        [make_instrument(BTC), make_instrument(ETH), make_instrument(SOL)]
    )
    market_repo = MarketDataRepository(session)
    for i in range(n_bars):
        await market_repo.upsert_klines(ids[BTC], "1h", [bar(i, 100 + i * 1.0)])
        await market_repo.upsert_klines(ids[ETH], "1h", [bar(i, 50 + i * 0.3)])
        await market_repo.upsert_klines(ids[SOL], "1h", [bar(i, 20 - i * 0.1)])
    return ids


async def _train_a_real_model(session: AsyncSession, owner_id: int, ids: dict[str, int], universe_id: int) -> int:
    train_start = T0 + 10 * HOUR
    train_end = T0 + 60 * HOUR
    val_end = T0 + 90 * HOUR
    repo = MLModelRunRepository(session, owner_id)
    run = await repo.create_run(
        name="auto-trade-test", algorithm=MLAlgorithm.RIDGE,
        feature_factor_names=["momentum_7"], target_horizon=1,
        universe_id=universe_id, interval="1h",
        train_start=train_start, train_end=train_end,
        val_start=train_end, val_end=val_end,
        sample_interval_hours=4, hyperparams={},
    )
    payload = await _execute_training(session, run)
    await repo.save_result(
        run.id, val_metrics_json=payload["val_metrics_json"],
        feature_importance_json=payload["feature_importance_json"], ic_series_json=payload["ic_series_json"],
    )
    await repo.mark_completed(run.id, artifact_path=payload["artifact_path"], finished_at=datetime.now(UTC))
    await session.commit()
    return run.id


async def _make_account(session: AsyncSession, user_id: int) -> int:
    account = await TradingRepository(session).create_account(
        user_id=user_id, name="auto-trade-test", settle_currency="USDT",
        wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await session.commit()
    return account.id


class TestRankTargets:
    def test_top_n_long_only_produces_equal_weights(self) -> None:
        targets = rank_targets({"BTC": 0.9, "ETH": 0.5, "SOL": -0.2}, top_n=2, allow_short=False)
        assert set(targets) == {"BTC", "ETH"}
        assert targets["BTC"] == targets["ETH"] == Decimal("0.5")

    def test_allow_short_splits_gross_exposure_in_half(self) -> None:
        targets = rank_targets({"BTC": 0.9, "ETH": 0.1, "SOL": -0.9}, top_n=1, allow_short=True)
        assert targets["BTC"] == Decimal("0.5")
        assert targets["SOL"] == Decimal("-0.5")

    def test_empty_scores_produce_no_targets(self) -> None:
        assert rank_targets({}, top_n=3, allow_short=False) == {}


class TestMinScoreGate:
    """"分数不够就别做"的门槛。

    **门槛为什么必要:** top-N 排名永远会挑满一个组合。实测过一次真实的
    tick——全池两个标的分别是 -0.0011 和 -0.0012,模型预测两个**都要跌**,
    而策略照样 100% 做多了其中"没那么差"的那个。
    """

    SCORES: ClassVar[dict[str, float]] = {"BTC": 0.9, "ETH": 0.5, "SOL": -0.2, "XRP": -0.9}

    def test_disabled_by_default_is_byte_identical_to_before(self) -> None:
        """既有账户的行为不能因为多了一个可选功能而悄悄变样(与
        `build_folds` 在 `folds=1` 时的处理同一条纪律)。"""
        for top_n in (1, 2, 3):
            for allow_short in (False, True):
                assert rank_targets(
                    self.SCORES, top_n=top_n, allow_short=allow_short
                ) == rank_targets(
                    self.SCORES, top_n=top_n, allow_short=allow_short, min_score=None
                )

    def test_an_all_negative_universe_produces_no_positions(self) -> None:
        """这是真实数据里出现过的那一幕:模型预测全池都要跌。"""
        scores = {"ETH/USDT:USDT": -0.0011308, "BTC/USDT:USDT": -0.0012330}
        assert rank_targets(scores, top_n=1, allow_short=False, min_score=0.0) == {}
        # 门槛关着的话,它照样会 100% 做多"没那么差"的那个。
        assert rank_targets(scores, top_n=1, allow_short=False) == {
            "ETH/USDT:USDT": Decimal(1)
        }

    def test_unqualified_slots_stay_in_cash_instead_of_concentrating(self) -> None:
        """**这是整个门槛最容易写错的地方。** 三个名额里只有一个够格时给它
        100%,等于把"机会变少了"读成了"信心变强了"——这两件事恰好相反。"""
        targets = rank_targets(self.SCORES, top_n=3, allow_short=False, min_score=0.8)
        assert targets == {"BTC": Decimal(1) / Decimal(3)}

    def test_everything_qualifying_matches_the_ungated_result(self) -> None:
        """门槛低到人人够格时,不该和没有门槛时有任何差别。"""
        gated = rank_targets(self.SCORES, top_n=2, allow_short=False, min_score=-10.0)
        plain = rank_targets(self.SCORES, top_n=2, allow_short=False)
        assert gated == plain

    def test_the_gate_is_symmetric_for_shorts(self) -> None:
        """做空的理由是"模型认为它要跌",跌得不够多同样不值得动手。"""
        # 门槛 0.8:BTC(0.9)够格做多;XRP(-0.9)够格做空;其余都不够。
        targets = rank_targets(self.SCORES, top_n=1, allow_short=True, min_score=0.8)
        assert targets == {"BTC": Decimal("0.5"), "XRP": Decimal("-0.5")}

    def test_one_side_failing_does_not_let_the_other_take_over(self) -> None:
        """多空各占一半的约定不变——空头没人够格时,多头也不该顶上来占满。"""
        scores = {"BTC": 0.9, "ETH": 0.5, "SOL": 0.4}
        targets = rank_targets(scores, top_n=1, allow_short=True, min_score=0.8)
        assert targets == {"BTC": Decimal("0.5")}

    def test_a_score_exactly_on_the_threshold_qualifies(self) -> None:
        """门槛的语义是"至少要有这么好",不是"必须比这更好"。"""
        assert rank_targets({"BTC": 0.5}, top_n=1, allow_short=False, min_score=0.5) == {
            "BTC": Decimal(1)
        }

    def test_a_negative_threshold_is_legitimate(self) -> None:
        """"只要不是太差就做"是一个真实的策略立场,不该被当成配置错误。"""
        targets = rank_targets(self.SCORES, top_n=2, allow_short=False, min_score=-0.5)
        assert set(targets) == {"BTC", "ETH"}

    def test_the_gross_exposure_never_exceeds_the_ungated_one(self) -> None:
        """门槛只该减少敞口,任何情况下都不该增加——增加的那一刻它就从
        风控变成了加杠杆。"""
        for top_n in (1, 2, 3, 4):
            for allow_short in (False, True):
                for threshold in (-1.0, -0.5, 0.0, 0.5, 0.9, 2.0):
                    gated = rank_targets(
                        self.SCORES, top_n=top_n, allow_short=allow_short, min_score=threshold
                    )
                    plain = rank_targets(self.SCORES, top_n=top_n, allow_short=allow_short)
                    assert sum(abs(w) for w in gated.values()) <= sum(
                        abs(w) for w in plain.values()
                    ) + Decimal("0.0000001"), f"{top_n=} {allow_short=} {threshold=}"


class TestIsDue:
    def test_never_run_is_always_due(self) -> None:
        config = type("C", (), {"last_run_at": None, "min_rebalance_interval_minutes": 60})()
        assert is_due(config, T0) is True

    def test_respects_the_configured_minimum_interval(self) -> None:
        config = type("C", (), {"last_run_at": T0, "min_rebalance_interval_minutes": 60})()
        assert is_due(config, T0 + timedelta(minutes=30)) is False
        assert is_due(config, T0 + timedelta(minutes=61)) is True


class TestRunAutoTradingTick:
    async def test_produces_real_orders_for_a_top_n_long_only_config(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_three_symbols(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        model_id = await _train_a_real_model(db_session, user.id, ids, universe.id)
        account_id = await _make_account(db_session, user.id)

        for symbol, price in [(BTC, "190"), (ETH, "80"), (SOL, "8")]:
            await seed_last_trade(real_redis, EXCHANGE, symbol, price)

        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, model_id=model_id, universe_id=universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.005"),
        )
        await db_session.commit()

        tick_ts = T0 + 90 * HOUR
        result = await run_auto_trading_tick(
            db_session, config, account_id=account_id, user_id=user.id, ts=tick_ts, redis=real_redis,
        )

        assert len(result.target_weights) == 1, "top_n=1,只该有一个目标标的"
        assert result.order_count >= 1, "真实产出了至少一笔订单"

        # 真的落库了,不是只在内存里推演——重新建一个引擎实例确认持仓存在。
        from app.services.paper_engine import PaperTradingEngine

        engine = await PaperTradingEngine.create(account_id, InstrumentRepository(db_session), TradingRepository(db_session))
        held = [s for s, p in engine.account.positions.items() if not p.is_flat]
        assert len(held) == 1
        assert held[0] in {BTC, ETH, SOL}

    async def test_the_liquidity_cap_blocks_an_order_the_market_cannot_absorb(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """**这一条证明流动性闸真的接在了实盘调仓路径上。**

        单元测试(`test_liquidity_guard.py`)验证的是判据本身;这里验证的是
        它确实被 `run_auto_trading_tick` 调用、拦下的单确实没有下出去、
        原因确实留了痕。种子数据里每根 bar 的成交额是价格 × 100,把上限压到
        万分之一,任何一笔调仓都会超。
        """
        user = await seed_default_user(db_session)
        ids = await _seed_three_symbols(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        model_id = await _train_a_real_model(db_session, user.id, ids, universe.id)
        account_id = await _make_account(db_session, user.id)

        for symbol, price in [(BTC, "190"), (ETH, "80"), (SOL, "8")]:
            await seed_last_trade(real_redis, EXCHANGE, symbol, price)

        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, model_id=model_id, universe_id=universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.005"),
            max_bar_participation=Decimal("0.0001"),
        )
        await db_session.commit()

        result = await run_auto_trading_tick(
            db_session, config, account_id=account_id, user_id=user.id,
            ts=T0 + 90 * HOUR, redis=real_redis,
        )

        assert result.order_count == 0, "超过流动性上限的加仓不该下出去"
        assert any("典型成交额" in s["reason"] for s in result.skipped), (
            f"拦下来必须留痕,实际 skipped = {result.skipped}"
        )

        from app.services.paper_engine import PaperTradingEngine

        engine = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )
        assert all(p.is_flat for p in engine.account.positions.values()), "不该有任何持仓"

    async def test_a_generous_cap_lets_the_same_tick_through(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """对照组。少了它,上一条测试无法区分"被流动性闸拦下"和"这个配置
        本来就下不出单"。"""
        user = await seed_default_user(db_session)
        ids = await _seed_three_symbols(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        model_id = await _train_a_real_model(db_session, user.id, ids, universe.id)
        account_id = await _make_account(db_session, user.id)

        for symbol, price in [(BTC, "190"), (ETH, "80"), (SOL, "8")]:
            await seed_last_trade(real_redis, EXCHANGE, symbol, price)

        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, model_id=model_id, universe_id=universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.005"),
            max_bar_participation=Decimal(10),
        )
        await db_session.commit()

        result = await run_auto_trading_tick(
            db_session, config, account_id=account_id, user_id=user.id,
            ts=T0 + 90 * HOUR, redis=real_redis,
        )
        assert result.order_count >= 1

    async def test_raises_skipped_for_an_empty_universe(self, db_session: AsyncSession, real_redis: Any) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_three_symbols(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        model_id = await _train_a_real_model(db_session, user.id, ids, universe.id)
        account_id = await _make_account(db_session, user.id)

        empty_universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc([], T0)
        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, model_id=model_id, universe_id=empty_universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.005"),
        )
        await db_session.commit()

        with pytest.raises(AutoTradingSkipped, match="标的池为空"):
            await run_auto_trading_tick(
                db_session, config, account_id=account_id, user_id=user.id,
                ts=T0 + 90 * HOUR, redis=real_redis,
            )

    async def test_raises_skipped_when_the_model_is_not_completed(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_three_symbols(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        account_id = await _make_account(db_session, user.id)

        never_trained = await MLModelRunRepository(db_session, user.id).create_run(
            name="never-trained", algorithm=MLAlgorithm.RIDGE, feature_factor_names=["momentum_7"],
            target_horizon=1, universe_id=universe.id, interval="1h",
            train_start=T0, train_end=T0 + 10 * HOUR, val_start=T0 + 10 * HOUR, val_end=T0 + 20 * HOUR,
            sample_interval_hours=4, hyperparams={},
        )
        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, model_id=never_trained.id, universe_id=universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.005"),
        )
        await db_session.commit()

        with pytest.raises(AutoTradingSkipped, match="模型不可用"):
            await run_auto_trading_tick(
                db_session, config, account_id=account_id, user_id=user.id,
                ts=T0 + 90 * HOUR, redis=real_redis,
            )


class TestRejectedReductionStopsIncreases:
    """**减仓没落地,就不能继续加仓。**

    调仓计划是"先减后加"排好序的,加仓所用的保证金是按"减仓单都成交了"算的。
    `place_order` 对被拒/结果未知只返回 `accepted=False`、不抛异常,循环以前
    只是不计数,接着照发后面的加仓单。
    """

    async def _tick_with_crafted_plan(
        self, db_session: AsyncSession, real_redis: Any, *, reject_sells: bool
    ) -> tuple[Any, str, str, int]:
        from unittest.mock import patch

        from app.services.paper_engine import PaperTradingEngine, PlaceOrderResult

        user = await seed_default_user(db_session)
        ids = await _seed_three_symbols(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        model_id = await _train_a_real_model(db_session, user.id, ids, universe.id)
        account_id = await _make_account(db_session, user.id)
        for symbol, price in [(BTC, "190"), (ETH, "80"), (SOL, "8")]:
            await seed_last_trade(real_redis, EXCHANGE, symbol, price)

        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, model_id=model_id, universe_id=universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.005"),
        )
        await db_session.commit()

        # 第一轮正常调仓,让账户持有一个多头仓位 X。
        first = await run_auto_trading_tick(
            db_session, config, account_id=account_id, user_id=user.id,
            ts=T0 + 90 * HOUR, redis=real_redis,
        )
        assert first.order_count >= 1
        engine = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )
        held = next(sym for sym, pos in engine.account.positions.items() if not pos.is_flat)
        held_qty = engine.account.positions[held].qty
        other = next(sym for sym in (BTC, ETH, SOL) if sym != held)

        # 第二轮:计划被换成"平掉 X(减仓)+ 买入 Y(加仓)"。
        crafted = RebalancePlan(
            orders=[market_order(held, -held_qty), market_order(other, Decimal(1))],
            target_weights={other: Decimal(1)},
            achieved_weights={other: Decimal(1)},
        )
        real_place_order = PaperTradingEngine.place_order

        async def place_order(self: Any, **kwargs: Any) -> Any:
            if reject_sells and kwargs["side"] is OrderSide.SELL:
                return PlaceOrderResult(
                    accepted=False, rejection=Rejection("exchange_rejected", "min notional")
                )
            return await real_place_order(self, **kwargs)

        with (
            patch.object(auto_trading_module, "plan_rebalance", return_value=crafted),
            patch.object(PaperTradingEngine, "place_order", place_order),
        ):
            result = await run_auto_trading_tick(
                db_session, config, account_id=account_id, user_id=user.id,
                ts=T0 + 91 * HOUR, redis=real_redis,
            )
        return result, held, other, user.id

    async def test_an_increase_is_skipped_when_a_reduction_was_rejected(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        result, held, other, _ = await self._tick_with_crafted_plan(
            db_session, real_redis, reject_sells=True
        )

        assert result.order_count == 0, "减仓被拒之后,加仓不该下出去"
        reasons = {s["symbol"]: s["reason"] for s in result.skipped}
        assert "min notional" in reasons[held], f"被拒的减仓必须留痕,实际 {result.skipped}"
        assert "跳过加仓" in reasons[other], f"被跳过的加仓必须留痕,实际 {result.skipped}"

    async def test_control_both_orders_go_out_when_the_reduction_is_accepted(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """对照组:证明上一条是因为减仓被拒才跳过,而不是这份计划本来就下不出去。"""
        result, _, _, _ = await self._tick_with_crafted_plan(
            db_session, real_redis, reject_sells=False
        )

        assert result.order_count == 2
        assert result.skipped == []


class TestCancelOwnRestingOrders:
    """挂单调仓每一轮先撤掉上一轮自己挂的单。

    **不撤会变成双倍仓位**:上一轮没成交的单还在盘口,这一轮又挂一批,两边
    都成交就是两倍的调仓量。市价模式下不存在这个问题(市价单立即成交),
    所以这一步只在 `maker_offset_bps` 非空时跑。
    """

    async def test_only_its_own_orders_are_cancelled(self, db_session: AsyncSession) -> None:
        """**用户自己在界面上挂的限价单必须原样留着。** 撤掉它是在毁掉
        用户的意图——而"撤掉这个账户所有未完结的单"正好会那样做。"""
        from app.domain.enums import OrderSource
        from app.repositories.trading import TradingRepository

        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = (await InstrumentRepository(db_session).upsert_many([make_instrument(BTC)]))[BTC]
        repo = TradingRepository(db_session)

        for source in (OrderSource.MANUAL, OrderSource.AUTO_TRADE, OrderSource.EMERGENCY):
            await repo.create_order(
                account_id=account_id, instrument_id=instrument_id,
                order=DomainOrder(
                    symbol=BTC, side=OrderSide.BUY, order_type=OrderType.LIMIT,
                    qty=Decimal(1), price=Decimal(100), client_order_id=f"co-{source.value}",
                ),
                status=OrderStatus.NEW, created_at_bar=T0, source=source,
            )
        await db_session.commit()

        found = await repo.list_open_orders_from_source(account_id, OrderSource.AUTO_TRADE)
        assert [o.client_order_id for o in found] == ["co-auto_trade"]

    async def test_submitting_and_unknown_are_never_cancelled(
        self, db_session: AsyncSession
    ) -> None:
        """`SUBMITTING` 时这笔单在交易所那边存不存在是未知的;
        `SUBMISSION_UNKNOWN` 是整个状态机里唯一一个刻意停下来等人的状态。
        两者都不能撤——挂单调仓不该为它们破例。"""
        from app.domain.enums import OrderSource
        from app.repositories.trading import TradingRepository

        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = (await InstrumentRepository(db_session).upsert_many([make_instrument(BTC)]))[BTC]
        repo = TradingRepository(db_session)

        for status in (OrderStatus.SUBMITTING, OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.NEW):
            await repo.create_order(
                account_id=account_id, instrument_id=instrument_id,
                order=DomainOrder(
                    symbol=BTC, side=OrderSide.BUY, order_type=OrderType.LIMIT,
                    qty=Decimal(1), price=Decimal(100), client_order_id=f"co-{status.value}",
                ),
                status=status, created_at_bar=T0, source=OrderSource.AUTO_TRADE,
            )
        await db_session.commit()

        found = await repo.list_open_orders_from_source(account_id, OrderSource.AUTO_TRADE)
        assert [o.client_order_id for o in found] == ["co-new"]

    async def test_a_failed_cancel_does_not_abort_the_whole_round(self) -> None:
        """一笔撤不掉不该让整个 tick 失败——那会连带触发熔断,而其余的单
        其实都撤干净了。撤不掉的那笔必须留痕:盘口上还挂着一笔这一轮没算
        进去的单,那正是"双倍仓位"的来源。"""
        from app.services.auto_trading import _cancel_own_resting_orders

        class FlakyEngine:
            def __init__(self) -> None:
                self.attempts: list[int] = []

            async def cancel_order_by_id(self, order_id: int) -> bool:
                self.attempts.append(order_id)
                if order_id == 2:
                    raise RuntimeError("交易所拒绝了这次撤单")
                return True

        class FakeRepo:
            async def list_open_orders_from_source(self, account_id: int, source: object):
                return [SimpleNamespace(id=1), SimpleNamespace(id=2), SimpleNamespace(id=3)]

        engine = FlakyEngine()
        canceled = await _cancel_own_resting_orders(engine, FakeRepo(), 51)  # type: ignore[arg-type]

        # 中间那笔失败,前后两笔照样撤掉了。
        assert engine.attempts == [1, 2, 3]
        assert canceled == 2


class TestScoringDataAlignment:
    """打分前的两道数据前提:横截面要对齐,数据不能陈旧。

    两条都不是理论风险,是这套自动调仓在真实数据上跑第一轮时实际发生的:
    标的池 16 个标的,只有 BTC 因为上一次回填多落了一根 1h 线,结果模型只
    对 BTC 一个打出了分,`top_n=3` 退化成 100% 全仓 BTC——而按共同时刻重新
    对齐后 BTC 在池子里排第 7。同一轮里那批 K 线还已经陈旧了 1.5 天,系统
    照样下了单。
    """

    async def test_one_symbol_being_a_bar_ahead_does_not_wipe_out_the_rest(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """**这一条盯的是一笔看起来完全正常、方向却相反的交易。**

        `build_panel` 按各标的自己的时间轴外连接,因子取面板最后一行。BTC 多
        一根线,最后一行就只有 BTC 有值,其余全是 NaN,被 `MLFactor.compute`
        正确地整行剔除——于是全池只剩 BTC 能打分。没有任何异常、没有 skip,
        审计行里是一笔权重 1.0 的正常调仓。
        """
        user = await seed_default_user(db_session)
        ids = await _seed_three_symbols(db_session)
        # 只给 BTC 多落一根线,完全复刻实测里的形态。
        await MarketDataRepository(db_session).upsert_klines(ids[BTC], "1h", [bar(120, 220.0)])
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        model_id = await _train_a_real_model(db_session, user.id, ids, universe.id)
        account_id = await _make_account(db_session, user.id)
        for symbol, price in [(BTC, "220"), (ETH, "80"), (SOL, "8")]:
            await seed_last_trade(real_redis, EXCHANGE, symbol, price)

        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, model_id=model_id, universe_id=universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.005"),
        )
        await db_session.commit()

        result = await run_auto_trading_tick(
            db_session, config, account_id=account_id, user_id=user.id,
            ts=T0 + 120 * HOUR, redis=real_redis,
        )

        assert set(result.scores) == {BTC, ETH, SOL}, (
            "全池三个标的都该有分;只剩 BTC 说明面板尾行没有对齐到共同时刻,"
            f"实际打出分的是 {sorted(result.scores)}"
        )

    async def test_stale_klines_skip_the_tick_instead_of_trading_on_them(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """K 线表停止更新时,打分照样算得出来、单照样下得出去。

        `load_klines` 取的是"截止 ts 的最后 N 根",对这些线有多旧一无所知。
        实测见过 1h K 线停在 1.5 天前而自动调仓每小时照常下单。
        """
        user = await seed_default_user(db_session)
        ids = await _seed_three_symbols(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        model_id = await _train_a_real_model(db_session, user.id, ids, universe.id)
        account_id = await _make_account(db_session, user.id)
        for symbol, price in [(BTC, "190"), (ETH, "80"), (SOL, "8")]:
            await seed_last_trade(real_redis, EXCHANGE, symbol, price)

        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, model_id=model_id, universe_id=universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.005"),
        )
        await db_session.commit()

        # 最后一根线在 T0+119h,本轮时间比它晚 36 小时(远超 3 个周期的余量)。
        with pytest.raises(AutoTradingSkipped, match="行情数据陈旧"):
            await run_auto_trading_tick(
                db_session, config, account_id=account_id, user_id=user.id,
                ts=T0 + 155 * HOUR, redis=real_redis,
            )

        assert not await TradingRepository(db_session).list_orders(account_id), (
            "跳过这一轮就不该留下任何订单"
        )
