"""自动调仓定时扫描(`app/worker.py::_run_auto_trading`)——Phase D。

**这是全项目第一个"系统自己决定下单"的自动化执行路径**,测试重点因此
不是"打分/调仓算得对不对"(那是 `test_auto_trading_service.py` 的事),
是这一层编排本身的安全阀:关闭/熔断的账户必须被跳过、还没到调仓间隔的
不该被处理、一个账户的未预期异常必须触发熔断且不connect影响同一轮扫描
里其它账户、熔断触发之后下一轮扫描不能重试。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.worker as worker_module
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
from app.services.realtime import LAST_TRADE_KEY
from app.worker import _execute_training, _run_auto_trading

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


async def _train_a_real_model(session: AsyncSession, owner_id: int, universe_id: int) -> int:
    train_start = T0 + 10 * HOUR
    train_end = T0 + 60 * HOUR
    val_end = T0 + 90 * HOUR
    repo = MLModelRunRepository(session, owner_id)
    run = await repo.create_run(
        name="worker-auto-trade-test", algorithm=MLAlgorithm.RIDGE,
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


async def _make_account(session: AsyncSession, user_id: int, name: str) -> int:
    account = await TradingRepository(session).create_account(
        user_id=user_id, name=name, settle_currency="USDT",
        wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await session.commit()
    return account.id


async def _setup(session: AsyncSession, real_redis: Any, *, name: str = "acct") -> dict[str, Any]:
    """一整套可以直接跑通一次 tick 的前置状态——真实标的、真实训练完成的
    模型、真实账户、Redis 里的真实标记价。返回值里带 `user_id`/`account_id`/
    `config` 这些测试要用到的句柄。
    """
    user = await seed_default_user(session)
    ids = await _seed_three_symbols(session)
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc(
        list(ids.values()), T0 + 10 * HOUR
    )
    model_id = await _train_a_real_model(session, user.id, universe.id)
    account_id = await _make_account(session, user.id, name)

    for symbol, price in [(BTC, "190"), (ETH, "80"), (SOL, "8")]:
        await real_redis.hset(LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=symbol), "price", price)

    return {"user_id": user.id, "universe_id": universe.id, "model_id": model_id, "account_id": account_id}


async def _enable(
    session: AsyncSession, account_id: int, *, model_id: int, universe_id: int, **overrides: Any
) -> None:
    defaults: dict[str, Any] = {
        "enabled": True, "top_n": 1, "allow_short": False, "leverage_cap": Decimal(1),
        "interval": "1h", "min_rebalance_interval_minutes": 60,
        "margin_buffer": Decimal("0.10"), "min_weight_change": Decimal("0.005"),
    }
    defaults.update(overrides)
    await AutoTradeRepository(session).upsert_config(
        account_id, model_id=model_id, universe_id=universe_id, **defaults
    )
    await session.commit()


class TestRunAutoTrading:
    async def test_processes_an_enabled_and_due_account(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        await _enable(db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"])

        stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        assert stats == {"processed": 1, "skipped": 0, "tripped": 0}
        repo = AutoTradeRepository(db_session)
        config = await repo.get_config(state["account_id"])
        assert config is not None
        assert config.last_run_at == T0 + 90 * HOUR
        assert config.kill_switch_tripped is False
        runs = await repo.list_runs(state["account_id"])
        assert len(runs) == 1
        assert runs[0].order_count >= 1
        assert runs[0].error is None

    async def test_disabled_accounts_are_never_processed(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"],
            enabled=False,
        )

        stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        assert stats == {"processed": 0, "skipped": 0, "tripped": 0}
        runs = await AutoTradeRepository(db_session).list_runs(state["account_id"])
        assert runs == []

    async def test_kill_switched_accounts_are_skipped_not_retried(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        await _enable(db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"])
        await AutoTradeRepository(db_session).trip_kill_switch(state["account_id"], reason="手动测试熔断")
        await db_session.commit()

        stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        assert stats == {"processed": 0, "skipped": 0, "tripped": 0}

    async def test_accounts_not_yet_due_are_skipped_without_an_audit_row(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"],
            min_rebalance_interval_minutes=60,
        )
        await AutoTradeRepository(db_session).update_last_run_at(state["account_id"], T0 + 90 * HOUR)
        await db_session.commit()

        # 只过了 5 分钟,还没到 60 分钟的最小调仓间隔。
        stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR + timedelta(minutes=5))

        assert stats == {"processed": 0, "skipped": 0, "tripped": 0}
        runs = await AutoTradeRepository(db_session).list_runs(state["account_id"])
        assert runs == [], "还没到点的跳过不该占审计表——这类跳过极其频繁"

    async def test_expected_skip_is_recorded_but_does_not_trip_the_kill_switch(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        empty_universe = await UniverseRepository(db_session, state["user_id"]).get_or_create_adhoc([], T0)
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=empty_universe.id,
        )

        stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        assert stats == {"processed": 0, "skipped": 1, "tripped": 0}
        repo = AutoTradeRepository(db_session)
        config = await repo.get_config(state["account_id"])
        assert config is not None
        assert config.kill_switch_tripped is False, "预期内的空转不该触发熔断"
        runs = await repo.list_runs(state["account_id"])
        assert len(runs) == 1
        assert "标的池为空" in (runs[0].error or "")

    async def test_an_unexpected_exception_trips_the_kill_switch_and_the_next_tick_does_not_retry(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        await _enable(db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"])

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=RuntimeError("模拟一次真正未预期的故障")
        ) as mocked:
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)
            assert mocked.call_count == 1

        assert stats == {"processed": 0, "skipped": 0, "tripped": 1}
        repo = AutoTradeRepository(db_session)
        config = await repo.get_config(state["account_id"])
        assert config is not None
        assert config.kill_switch_tripped is True
        assert "模拟一次真正未预期的故障" in (config.kill_switch_reason or "")
        runs = await repo.list_runs(state["account_id"])
        assert len(runs) == 1
        assert "RuntimeError" in (runs[0].error or "")

        # 熔断已经置位——即便 mock 还在,下一轮扫描也不该再调用它一次,
        # 因为 `list_enabled()` 已经把这个账户过滤掉了。这是"不重试"这条
        # 安全阀真正被验证到的地方,不是靠 mock 调用次数巧合对上。
        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=RuntimeError("不该再被调用")
        ) as mocked_again:
            stats_again = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 91 * HOUR)
            assert mocked_again.call_count == 0

        assert stats_again == {"processed": 0, "skipped": 0, "tripped": 0}

    async def test_one_accounts_failure_does_not_break_processing_of_other_accounts(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """回归测试——实测复现过一次真实 bug:同一轮扫描共用一个 `session`,
        账户 A 失败时 `session.rollback()` 会让这个 session 里全部 ORM 对象
        过期,账户 B 如果还在读原始的 `AutoTradeConfig` 行属性(而不是进
        循环前就拷贝好的快照),会在懒加载时直接炸 `MissingGreenlet`——
        `snapshot_config`(`app/services/auto_trading.py`)修的就是这个。
        这里用两个账户、只让第一个失败,断言第二个完全不受影响地跑完。
        """
        state = await _setup(db_session, real_redis, name="acct-a")
        account_b_id = await _make_account(db_session, state["user_id"], "acct-b")
        await _enable(db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"])
        await _enable(db_session, account_b_id, model_id=state["model_id"], universe_id=state["universe_id"])

        real_tick = worker_module.run_auto_trading_tick

        async def flaky_tick(session: AsyncSession, config: Any, **kwargs: Any) -> Any:
            if config.account_id == state["account_id"]:
                raise RuntimeError("账户 A 故意失败")
            return await real_tick(session, config, **kwargs)

        with patch.object(worker_module, "run_auto_trading_tick", side_effect=flaky_tick):
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        assert stats == {"processed": 1, "skipped": 0, "tripped": 1}
        repo = AutoTradeRepository(db_session)
        config_a = await repo.get_config(state["account_id"])
        config_b = await repo.get_config(account_b_id)
        assert config_a is not None
        assert config_a.kill_switch_tripped is True
        assert config_b is not None
        assert config_b.kill_switch_tripped is False
        assert config_b.last_run_at == T0 + 90 * HOUR
        runs_b = await repo.list_runs(account_b_id)
        assert len(runs_b) == 1
        assert runs_b[0].error is None
        assert runs_b[0].order_count >= 1
