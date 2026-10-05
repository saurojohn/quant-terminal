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
from app.models.account import AccountEquitySnapshot
from app.models.ml import MLAlgorithm
from app.repositories.auto_trade import AutoTradeRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.trading import TradingRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from app.services.auto_trading import AutoTradingPartiallyExecuted, AutoTradingTickResult
from app.services.live_health import clear_ws_subscription, mark_ws_subscription_alive
from app.services.tick_lock import acquire_tick_lock, release_tick_lock
from app.worker import _execute_training, _run_auto_trading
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
        await seed_last_trade(real_redis, EXCHANGE, symbol, price)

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


async def _setup_live(session: AsyncSession, *, name: str = "live-acct") -> dict[str, Any]:
    """实盘账户的最小前置状态(实盘 Phase 4)——`run_auto_trading_tick`
    在这些测试里全程被 mock 掉(健康检查在调它之前就短路了),所以
    `model_id`/`universe_id` 只需要满足外键约束,不需要是真正训练完成
    的模型(与 `_setup` 不同,不需要真实标的/K 线/Redis 标记价)。
    """
    user = await seed_default_user(session)
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc([], T0)
    model_repo = MLModelRunRepository(session, user.id)
    run = await model_repo.create_run(
        name="live-health-check-test", algorithm=MLAlgorithm.RIDGE,
        feature_factor_names=["momentum_7"], target_horizon=1,
        universe_id=universe.id, interval="1h",
        train_start=T0, train_end=T0 + HOUR, val_start=T0 + HOUR, val_end=T0 + 2 * HOUR,
        sample_interval_hours=4, hyperparams={},
    )
    await session.commit()

    trading_repo = TradingRepository(session)
    account = await trading_repo.create_live_account(
        user_id=user.id, name=name, exchange=EXCHANGE, settle_currency="USDT",
        margin_mode=MarginMode.CROSS, position_mode=PositionMode.ONE_WAY,
        maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await trading_repo.upsert_credentials(
        account.id, api_key_encrypted="x", api_secret_encrypted="y", is_testnet=True,
    )
    await session.commit()
    return {"user_id": user.id, "universe_id": universe.id, "model_id": run.id, "account_id": account.id}


class TestLiveConnectionHealthCheck:
    """实盘账户 tick 前置检查——**两条判据都必须通过**才允许下单:凭据最近
    确认可用过(REST 侧,实盘 Phase 4),且 WebSocket 监听服务正在上报这个
    账户的订阅存活(实盘 Phase 5)。全程 mock 掉 `run_auto_trading_tick`:
    这里测的是健康检查本身的编排,不是调仓逻辑,复用 `test_auto_trading_
    service.py` 已经覆盖过的那部分没有意义。
    """

    async def test_missing_credentials_trips_the_kill_switch_without_calling_the_tick(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup_live(db_session)
        trading_repo = TradingRepository(db_session)
        credentials = await trading_repo.get_credentials(state["account_id"])
        assert credentials is not None
        await db_session.delete(credentials)
        await db_session.commit()
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"],
            max_notional_per_tick=Decimal(1000),
            # 实盘启用要求三个安全阀齐全(`list_enabled` 的第二道防线)——
            # 少填任何一个,这个账户根本进不了调仓队列,这些用例要测的
            # 连接健康检查分支就永远走不到。
            max_drawdown_pct=Decimal("0.15"),
            max_daily_loss_pct=Decimal("0.10"),
        )

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=AssertionError("不该被调用")
        ) as mocked:
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)
            assert mocked.call_count == 0

        assert stats == {"processed": 0, "skipped": 0, "tripped": 1}
        config = await AutoTradeRepository(db_session).get_config(state["account_id"])
        assert config is not None
        assert config.kill_switch_tripped is True
        assert "连接健康检查未通过" in (config.kill_switch_reason or "")

    async def test_never_verified_trips_the_kill_switch(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup_live(db_session)
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"],
            max_notional_per_tick=Decimal(1000),
            # 实盘启用要求三个安全阀齐全(`list_enabled` 的第二道防线)——
            # 少填任何一个,这个账户根本进不了调仓队列,这些用例要测的
            # 连接健康检查分支就永远走不到。
            max_drawdown_pct=Decimal("0.15"),
            max_daily_loss_pct=Decimal("0.10"),
        )

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=AssertionError("不该被调用")
        ) as mocked:
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)
            assert mocked.call_count == 0

        assert stats == {"processed": 0, "skipped": 0, "tripped": 1}

    async def test_stale_verification_trips_the_kill_switch(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup_live(db_session)
        await TradingRepository(db_session).mark_credentials_verified(
            state["account_id"], ts=T0 - timedelta(minutes=10)
        )
        await db_session.commit()
        await mark_ws_subscription_alive(real_redis, state["account_id"])
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"],
            max_notional_per_tick=Decimal(1000),
            # 实盘启用要求三个安全阀齐全(`list_enabled` 的第二道防线)——
            # 少填任何一个,这个账户根本进不了调仓队列,这些用例要测的
            # 连接健康检查分支就永远走不到。
            max_drawdown_pct=Decimal("0.15"),
            max_daily_loss_pct=Decimal("0.10"),
        )

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=AssertionError("不该被调用")
        ) as mocked:
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)
            assert mocked.call_count == 0

        assert stats == {"processed": 0, "skipped": 0, "tripped": 1}

    async def test_dead_websocket_listener_trips_the_kill_switch_even_when_rest_is_fresh(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """实盘 Phase 5 的核心场景:REST 对账 cron 一切正常(凭据时间戳很
        新鲜),但实时成交监听服务已经死了/一个订阅都没建立起来。

        旧实现只看 `last_verified_at`,这种情况下会判定"连接健康"继续用
        真实资金下单——而系统对刚下的单能不能及时看到成交毫无保证。
        """
        state = await _setup_live(db_session)
        await TradingRepository(db_session).mark_credentials_verified(
            state["account_id"], ts=T0 - timedelta(minutes=2)
        )
        await db_session.commit()
        # 刻意不写心跳——模拟 live_fill_listener 没在跑/该账户订阅未建立。
        await clear_ws_subscription(real_redis, state["account_id"])
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"],
            max_notional_per_tick=Decimal(1000),
            # 实盘启用要求三个安全阀齐全(`list_enabled` 的第二道防线)——
            # 少填任何一个,这个账户根本进不了调仓队列,这些用例要测的
            # 连接健康检查分支就永远走不到。
            max_drawdown_pct=Decimal("0.15"),
            max_daily_loss_pct=Decimal("0.10"),
        )

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=AssertionError("不该被调用")
        ) as mocked:
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)
            assert mocked.call_count == 0

        assert stats == {"processed": 0, "skipped": 0, "tripped": 1}
        config = await AutoTradeRepository(db_session).get_config(state["account_id"])
        assert config is not None
        assert config.kill_switch_tripped is True

    async def test_no_redis_is_treated_as_unhealthy_not_as_healthy(
        self, db_session: AsyncSession
    ) -> None:
        """fail-closed:拿不到 Redis 就查不了 WebSocket 存活,这种"不确定"
        必须按不健康处理(见 `live_health.py` 模块文档字符串)——猜"应该
        没事"的代价是在成交回报可能已经断流的情况下继续下真单。"""
        state = await _setup_live(db_session)
        await TradingRepository(db_session).mark_credentials_verified(
            state["account_id"], ts=T0 - timedelta(minutes=2)
        )
        await db_session.commit()
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"],
            max_notional_per_tick=Decimal(1000),
            # 实盘启用要求三个安全阀齐全(`list_enabled` 的第二道防线)——
            # 少填任何一个,这个账户根本进不了调仓队列,这些用例要测的
            # 连接健康检查分支就永远走不到。
            max_drawdown_pct=Decimal("0.15"),
            max_daily_loss_pct=Decimal("0.10"),
        )

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=AssertionError("不该被调用")
        ) as mocked:
            stats = await _run_auto_trading(db_session, redis=None, now=T0)
            assert mocked.call_count == 0

        assert stats == {"processed": 0, "skipped": 0, "tripped": 1}

    async def test_both_conditions_met_lets_the_tick_proceed(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup_live(db_session)
        await TradingRepository(db_session).mark_credentials_verified(
            state["account_id"], ts=T0 - timedelta(minutes=2)
        )
        await db_session.commit()
        await mark_ws_subscription_alive(real_redis, state["account_id"])
        await _enable(
            db_session, state["account_id"], model_id=state["model_id"], universe_id=state["universe_id"],
            max_notional_per_tick=Decimal(1000),
            # 实盘启用要求三个安全阀齐全(`list_enabled` 的第二道防线)——
            # 少填任何一个,这个账户根本进不了调仓队列,这些用例要测的
            # 连接健康检查分支就永远走不到。
            max_drawdown_pct=Decimal("0.15"),
            max_daily_loss_pct=Decimal("0.10"),
        )

        canned_result = AutoTradingTickResult(
            target_weights={}, achieved_weights={}, skipped=[], scaled_down=None, order_count=0,
        )
        with patch.object(
            worker_module, "run_auto_trading_tick", return_value=canned_result
        ) as mocked:
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)
            assert mocked.call_count == 1

        assert stats == {"processed": 1, "skipped": 0, "tripped": 0}
        config = await AutoTradeRepository(db_session).get_config(state["account_id"])
        assert config is not None
        assert config.kill_switch_tripped is False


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


class TestPartialExecutionIsRecordedHonestly:
    """**审计流水不能说谎。** 下单循环里每一笔都由 `LiveTradingEngine.
    place_order` 各自 commit(幂等状态机要求提交前就落库),所以第 N 笔失败时
    前 N-1 笔既撤不回交易所、本地订单行也已经落了。`except` 分支那句
    `session.rollback()` 对它们毫无作用——如果审计行继续无条件写
    `order_count=0`,事后排查熔断的人会得出"这轮一单没下"的错误结论,
    而仓位其实已经变了。
    """

    async def test_orders_submitted_before_the_failure_are_counted(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"],
            model_id=state["model_id"], universe_id=state["universe_id"],
        )

        async def fail_after_two(session: AsyncSession, config: Any, **kwargs: Any) -> Any:
            raise AutoTradingPartiallyExecuted(RuntimeError("交易所连不上了"), 2)

        with patch.object(worker_module, "run_auto_trading_tick", side_effect=fail_after_two):
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        assert stats == {"processed": 0, "skipped": 0, "tripped": 1}
        runs = await AutoTradeRepository(db_session).list_runs(state["account_id"], limit=1)
        assert runs[0].order_count == 2, "已经提交出去的 2 笔被记成了 0"
        # 熔断原因要把这件事顶到最前面——它是给人看的,不该埋在堆栈里。
        assert "已向交易所提交 2 笔订单" in (runs[0].error or "")

    async def test_a_failure_before_any_order_still_records_zero(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """普通异常(不带已提交笔数)仍然记 0——这时 0 是真话。"""
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"],
            model_id=state["model_id"], universe_id=state["universe_id"],
        )

        async def boom(session: AsyncSession, config: Any, **kwargs: Any) -> Any:
            raise RuntimeError("还没下单就炸了")

        with patch.object(worker_module, "run_auto_trading_tick", side_effect=boom):
            await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        runs = await AutoTradeRepository(db_session).list_runs(state["account_id"], limit=1)
        assert runs[0].order_count == 0


class TestTickLock:
    """账户级互斥锁——防的是上一轮 tick 还没跑完、下一轮又进来下第二套单。
    见 `app/services/tick_lock.py` 的模块文档字符串。
    """

    async def test_skips_the_account_when_a_previous_tick_still_holds_the_lock(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"],
            model_id=state["model_id"], universe_id=state["universe_id"],
        )
        # 模拟"上一轮 tick 还在跑":锁已经被持有。
        held = await acquire_tick_lock(real_redis, state["account_id"])
        assert held is not None

        try:
            with patch.object(
                worker_module, "run_auto_trading_tick",
                side_effect=AssertionError("锁被别人持有时不该执行 tick"),
            ) as mocked:
                stats = await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)
                assert mocked.call_count == 0
        finally:
            await release_tick_lock(real_redis, state["account_id"], held)

        assert stats == {"processed": 0, "skipped": 1, "tripped": 0}

    async def test_releases_the_lock_after_a_normal_tick(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """锁必须在 tick 结束后释放,否则这个账户之后永远跑不了(直到 TTL)。"""
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"],
            model_id=state["model_id"], universe_id=state["universe_id"],
        )

        await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        # 能重新拿到锁 = 上一轮确实释放了。
        token = await acquire_tick_lock(real_redis, state["account_id"])
        assert token is not None, "tick 跑完之后锁没有被释放"
        await release_tick_lock(real_redis, state["account_id"], token)

    async def test_releases_the_lock_even_when_the_tick_fails(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """异常路径也要释放——`finally` 覆盖 `except` 分支里的 `continue`。"""
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"],
            model_id=state["model_id"], universe_id=state["universe_id"],
        )

        async def boom(session: AsyncSession, config: Any, **kwargs: Any) -> Any:
            raise RuntimeError("炸了")

        with patch.object(worker_module, "run_auto_trading_tick", side_effect=boom):
            await _run_auto_trading(db_session, redis=real_redis, now=T0 + 90 * HOUR)

        token = await acquire_tick_lock(real_redis, state["account_id"])
        assert token is not None, "tick 失败之后锁没有被释放"
        await release_tick_lock(real_redis, state["account_id"], token)

    async def test_release_only_deletes_a_lock_you_own(self, real_redis: Any) -> None:
        """竞态防护:锁 TTL 过期后别人拿到了新锁,这时旧持有者来释放不能把
        **别人的**锁删掉——否则第三轮 tick 又能进来,并发就此发生。"""
        account_id = 999_001
        mine = await acquire_tick_lock(real_redis, account_id)
        assert mine is not None
        try:
            await release_tick_lock(real_redis, account_id, "别人的-token")
            # 我的锁还在:拿不到第二把。
            assert await acquire_tick_lock(real_redis, account_id) is None
        finally:
            await release_tick_lock(real_redis, account_id, mine)


class TestDrawdownCircuitBreaker:
    """回撤 / 日亏熔断的 tick 前置检查。

    **这是现有安全阀里唯一一条"结果反馈型"的。** 另外四条全是"单次 tick 的
    几何形状"约束,没有一条读取盈亏——只要代码不报错、交易所连得上,系统
    就会一直下单,哪怕账户在过去六小时里跌掉四成。
    """

    async def _account_with_equity(
        self,
        session: AsyncSession,
        real_redis: Any,
        points: list[tuple[int, str]],
        **valves: Any,
    ) -> dict[str, Any]:
        """建一个模拟盘账户 + 一串权益采样。`points` 是 `(小时前, 权益)`。"""
        state = await _setup(session, real_redis)
        await _enable(
            session, state["account_id"], model_id=state["model_id"],
            universe_id=state["universe_id"], **valves,
        )
        repo = TradingRepository(session)
        for hours_ago, equity in points:
            await repo.record_equity_snapshot(
                state["account_id"],
                ts=T0 - timedelta(hours=hours_ago),
                equity=Decimal(equity),
                wallet_balance=Decimal(equity),
                margin_ratio=None,
            )
        await session.commit()
        return state

    async def test_a_drawdown_past_the_limit_trips_the_kill_switch(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await self._account_with_equity(
            db_session, real_redis,
            [(10, "100000"), (1, "80000")],  # 自高点回撤 20%
            max_drawdown_pct=Decimal("0.15"),
        )

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=AssertionError("不该被调用")
        ):
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)

        assert stats["tripped"] == 1
        config = await AutoTradeRepository(db_session).get_config(state["account_id"])
        assert config is not None
        assert config.kill_switch_tripped is True
        # 熔断原因要写清楚跌了多少、阈值是多少——半夜排查的人只看得到这句话。
        assert "回撤" in (config.kill_switch_reason or "")
        assert "20.00%" in (config.kill_switch_reason or "")

    async def test_a_healthy_account_is_not_tripped(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """**误判的代价同样实在**:把一个正在赚钱的账户停掉,用户下次发现
        可能已经错过了整段行情。"""
        await self._account_with_equity(
            db_session, real_redis,
            [(10, "100000"), (1, "110000")],
            max_drawdown_pct=Decimal("0.15"),
        )

        with patch.object(worker_module, "run_auto_trading_tick") as mocked:
            mocked.return_value = AutoTradingTickResult(target_weights={}, achieved_weights={})
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)

        assert stats["tripped"] == 0
        assert mocked.called, "健康账户的 tick 应该照常执行"

    async def _account_with_dense_equity(
        self,
        session: AsyncSession,
        real_redis: Any,
        samples: list[tuple[timedelta, str]],
        **valves: Any,
    ) -> dict[str, Any]:
        """与 `_account_with_equity` 同义,但 `samples` 是 `(距 T0 多久, 权益)`,
        且批量写入——密集采样的测试要写几千行,逐条 upsert 太慢。"""
        state = await _setup(session, real_redis)
        await _enable(
            session, state["account_id"], model_id=state["model_id"],
            universe_id=state["universe_id"], **valves,
        )
        session.add_all(
            AccountEquitySnapshot(
                account_id=state["account_id"],
                ts=T0 - ago,
                equity=Decimal(equity),
                wallet_balance=Decimal(equity),
                margin_ratio=None,
            )
            for ago, equity in samples
        )
        await session.commit()
        return state

    # 采样节奏与生产一致(`sample_account_equity` 每 5 分钟一次),数量要超过
    # `list_equity_snapshots` 的默认 5000 条上限——约 17 天的采样就够了。
    _STEP = timedelta(minutes=5)
    _DENSE = 6000

    async def test_recent_loss_is_seen_when_samples_exceed_the_row_limit(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """**回归测试:取数截断丢掉的是最新那一端。** 升序取前 5000 条时,账户
        跑过约 17 天后读到的 `history[-1]` 是十几天前的权益,熔断对最近的
        亏损完全失明。这里旧采样全是 100000、最近 8 小时跌到 80000——旧实现
        只看得到前者,不会熔断。"""
        recent = 100  # 最近 100 条 ≈ 8 小时
        samples = [
            (self._STEP * (self._DENSE - i), "100000" if i < self._DENSE - recent else "80000")
            for i in range(self._DENSE)
        ]
        state = await self._account_with_dense_equity(
            db_session, real_redis, samples, max_drawdown_pct=Decimal("0.15"),
        )

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=AssertionError("不该被调用")
        ):
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)

        assert stats["tripped"] == 1
        config = await AutoTradeRepository(db_session).get_config(state["account_id"])
        assert config is not None and config.kill_switch_tripped is True
        assert "20.00%" in (config.kill_switch_reason or "")

    async def test_peak_older_than_the_fetched_rows_still_counts(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """取回来的只是最近一段采样,更早的历史高点要靠聚合查询补上。窗口内
        60 天前有过 100000;最近 17 天在 90000 附近,最新跌到 84000——相对
        取回的那段只跌了 6.7%,相对真正的峰值跌了 16%,应当熔断。"""
        samples: list[tuple[timedelta, str]] = [(timedelta(days=60), "100000")]
        recent = 50
        samples += [
            (self._STEP * (self._DENSE - i), "90000" if i < self._DENSE - recent else "84000")
            for i in range(self._DENSE)
        ]
        state = await self._account_with_dense_equity(
            db_session, real_redis, samples, max_drawdown_pct=Decimal("0.15"),
        )

        with patch.object(
            worker_module, "run_auto_trading_tick", side_effect=AssertionError("不该被调用")
        ):
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)

        assert stats["tripped"] == 1
        config = await AutoTradeRepository(db_session).get_config(state["account_id"])
        assert config is not None and config.kill_switch_tripped is True
        assert "16.00%" in (config.kill_switch_reason or "")

    async def test_dense_healthy_history_is_not_tripped(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """对照:同样超过行数上限的采样量,权益平稳就不该熔断——保证上面两条
        是因为数据而触发,不是因为取数改了之后总会触发。"""
        samples = [(self._STEP * (self._DENSE - i), "100000") for i in range(self._DENSE)]
        await self._account_with_dense_equity(
            db_session, real_redis, samples,
            max_drawdown_pct=Decimal("0.15"), max_daily_loss_pct=Decimal("0.1"),
        )

        with patch.object(worker_module, "run_auto_trading_tick") as mocked:
            mocked.return_value = AutoTradingTickResult(target_weights={}, achieved_weights={})
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)

        assert stats["tripped"] == 0
        assert mocked.called

    async def test_no_thresholds_configured_means_no_check(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """模拟盘账户通常不填这两项。不填 = 不检查,而且**一次数据库查询
        都不该发**(见 `_check_drawdown_guard` 的提前返回)。"""
        await self._account_with_equity(db_session, real_redis, [(10, "100000"), (1, "10000")])

        with patch.object(worker_module, "run_auto_trading_tick") as mocked:
            mocked.return_value = AutoTradingTickResult(target_weights={}, achieved_weights={})
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)

        assert stats["tripped"] == 0

    async def test_an_account_with_no_equity_history_is_not_tripped(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """账户刚建、还没采过样:没有基线。**把"不知道"当成"出事了"会在
        每个新账户的第一次 tick 就把它停掉。**"""
        await self._account_with_equity(db_session, real_redis, [], max_drawdown_pct=Decimal("0.15"))

        with patch.object(worker_module, "run_auto_trading_tick") as mocked:
            mocked.return_value = AutoTradingTickResult(target_weights={}, achieved_weights={})
            stats = await _run_auto_trading(db_session, redis=real_redis, now=T0)

        assert stats["tripped"] == 0

    async def test_the_tick_is_recorded_as_a_skipped_run_with_the_reason(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """熔断也要在 `auto_trade_runs` 里留一行——审计流水不能因为"这轮
        没下单"就断掉,否则事后看不出系统是停了还是根本没跑。"""
        state = await self._account_with_equity(
            db_session, real_redis, [(10, "100000"), (1, "80000")],
            max_drawdown_pct=Decimal("0.15"),
        )

        with patch.object(worker_module, "run_auto_trading_tick", side_effect=AssertionError):
            await _run_auto_trading(db_session, redis=real_redis, now=T0)

        runs = await AutoTradeRepository(db_session).list_runs(state["account_id"], limit=5)
        assert runs
        assert runs[0].order_count == 0
        assert "回撤" in (runs[0].error or "")


class TestAuditRowRecordsTheDataTimestamp:
    """审计行必须记下**这一轮看到的行情停在什么时候**(`data_as_of`)。

    **这一列是被一次查不下去的调查逼出来的。** 实测中 K 线表冻结在 07:00
    不再更新,陈旧检查把大多数轮次正确拦下,却有三轮通过并走完了完整打分
    (四轮 `scores` 逐字节相同,证明用的是同一份冻结数据)。事后无法判定
    那几轮当时看到的 `as_of` 是什么 —— 审计行里根本没记,只能靠推理。

    `ts` 是"这一轮什么时候跑的",`data_as_of` 是"它看到的世界停在什么时候",
    **两者之差就是决策依据有多旧**。而这个数字过了就没了:`model_id` 至少
    还能从配置里事后推断,行情时刻不能。

    成功与跳过都要写 —— 跳过时它恰恰就是跳过的原因本身。
    """

    async def test_a_successful_run_records_it(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"],
            model_id=state["model_id"], universe_id=state["universe_id"],
        )

        now = T0 + 90 * HOUR
        await _run_auto_trading(db_session, redis=real_redis, now=now)

        runs = await AutoTradeRepository(db_session).list_runs(state["account_id"])
        assert len(runs) == 1 and runs[0].error is None
        assert runs[0].data_as_of is not None, (
            "成功的轮次也要记下它用的行情时刻 —— 只在跳过时记,就答不出"
            "'那笔成交是基于实时行情还是一份冻结快照'"
        )
        # 这批测试数据的 K 线一直铺到 tick 时刻,所以 as_of 就是那一刻。
        assert runs[0].data_as_of == now

    async def test_a_stale_data_skip_records_the_frozen_timestamp(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """跳过那条路径最需要它:陈旧本身就是跳过的原因。

        少了这一列,审计行只留下一句人写的理由,留不下那个能被后来的人
        重新验算的数字。
        """
        state = await _setup(db_session, real_redis)
        await _enable(
            db_session, state["account_id"],
            model_id=state["model_id"], universe_id=state["universe_id"],
        )

        # K 线铺到 T0+119h;把 tick 时刻推到远超 3 个周期之后。
        stats = await _run_auto_trading(
            db_session, redis=real_redis, now=T0 + 200 * HOUR
        )

        assert stats["skipped"] == 1
        runs = await AutoTradeRepository(db_session).list_runs(state["account_id"])
        assert len(runs) == 1
        assert runs[0].error is not None and "行情数据陈旧" in runs[0].error
        assert runs[0].data_as_of is not None, (
            "陈旧跳过的那一行没有记下 as_of —— 这正是当初查不下去的原因"
        )
        assert runs[0].data_as_of < T0 + 200 * HOUR
