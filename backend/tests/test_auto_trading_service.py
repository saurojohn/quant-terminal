"""模拟盘实时自动调仓的核心 tick 逻辑(Phase D)——用真实训练出来的模型、
真实账户、真实(或真实连接的)Redis 标记价跑一遍完整链路,不是断言"函数
被调用过"。

真实 Redis 用与 `test_paper_driver.py::real_redis` 同一个 fixture 模式:
ping 不通就跳过,不在 CI/开发机没起 Redis 时把这类测试变成假阳性通过。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    PositionMode,
)
from app.domain.instruments import Instrument
from app.domain.market_data import Kline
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
    _rank_targets,
    is_due,
    run_auto_trading_tick,
)
from app.services.realtime import LAST_TRADE_KEY
from app.worker import _execute_training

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
        targets = _rank_targets({"BTC": 0.9, "ETH": 0.5, "SOL": -0.2}, top_n=2, allow_short=False)
        assert set(targets) == {"BTC", "ETH"}
        assert targets["BTC"] == targets["ETH"] == Decimal("0.5")

    def test_allow_short_splits_gross_exposure_in_half(self) -> None:
        targets = _rank_targets({"BTC": 0.9, "ETH": 0.1, "SOL": -0.9}, top_n=1, allow_short=True)
        assert targets["BTC"] == Decimal("0.5")
        assert targets["SOL"] == Decimal("-0.5")

    def test_empty_scores_produce_no_targets(self) -> None:
        assert _rank_targets({}, top_n=3, allow_short=False) == {}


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
            await real_redis.hset(LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=symbol), "price", price)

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
