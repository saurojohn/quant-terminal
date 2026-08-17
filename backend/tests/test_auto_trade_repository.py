"""`AutoTradeRepository`(Phase D)——配置的 upsert 语义、`list_enabled` 的
过滤条件、熔断置位/复位、审计流水的读写。不依赖训练好的模型或真实
Redis——这里只测仓储本身的 CRUD 行为,tick 逻辑的正确性在
`test_auto_trading_service.py` 里已经用真实模型验证过。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MarginMode, PositionMode
from app.models.ml import MLAlgorithm
from app.repositories.auto_trade import AutoTradeRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.trading import TradingRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)

MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


async def _make_account(session: AsyncSession, user_id: int, name: str = "repo-test") -> int:
    account = await TradingRepository(session).create_account(
        user_id=user_id, name=name, settle_currency="USDT",
        wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await session.commit()
    return account.id


async def _make_model_and_universe(session: AsyncSession, user_id: int) -> tuple[int, int]:
    universe = await UniverseRepository(session, user_id).get_or_create_adhoc([], T0)
    run = await MLModelRunRepository(session, user_id).create_run(
        name="repo-test-model", algorithm=MLAlgorithm.RIDGE, feature_factor_names=["momentum_7"],
        target_horizon=1, universe_id=universe.id, interval="1h",
        train_start=T0, train_end=T0 + 10 * HOUR, val_start=T0 + 10 * HOUR, val_end=T0 + 20 * HOUR,
        sample_interval_hours=4, hyperparams={},
    )
    await session.commit()
    return run.id, universe.id


def _config_kwargs(model_id: int, universe_id: int, **overrides: object) -> dict:
    defaults = {
        "model_id": model_id, "universe_id": universe_id, "enabled": True,
        "top_n": 3, "allow_short": False, "leverage_cap": Decimal(1), "interval": "1h",
        "min_rebalance_interval_minutes": 60, "margin_buffer": Decimal("0.10"),
        "min_weight_change": Decimal("0.005"),
    }
    defaults.update(overrides)
    return defaults


class TestUpsertConfig:
    async def test_creates_a_new_config_row(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        model_id, universe_id = await _make_model_and_universe(db_session, user.id)

        config = await AutoTradeRepository(db_session).upsert_config(
            account_id, **_config_kwargs(model_id, universe_id)
        )
        await db_session.commit()

        assert config.account_id == account_id
        assert config.top_n == 3
        assert config.kill_switch_tripped is False

    async def test_a_second_call_updates_the_same_row_not_creates_a_new_one(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        model_id, universe_id = await _make_model_and_universe(db_session, user.id)
        repo = AutoTradeRepository(db_session)

        await repo.upsert_config(account_id, **_config_kwargs(model_id, universe_id, top_n=3))
        await repo.upsert_config(account_id, **_config_kwargs(model_id, universe_id, top_n=5))
        await db_session.commit()

        config = await repo.get_config(account_id)
        assert config is not None
        assert config.top_n == 5, "第二次调用必须是更新,不是插入了第二行"


class TestListEnabled:
    async def test_excludes_disabled_and_kill_switched_accounts(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        model_id, universe_id = await _make_model_and_universe(db_session, user.id)
        repo = AutoTradeRepository(db_session)

        enabled_id = await _make_account(db_session, user.id, "enabled")
        disabled_id = await _make_account(db_session, user.id, "disabled")
        tripped_id = await _make_account(db_session, user.id, "tripped")

        await repo.upsert_config(enabled_id, **_config_kwargs(model_id, universe_id, enabled=True))
        await repo.upsert_config(disabled_id, **_config_kwargs(model_id, universe_id, enabled=False))
        await repo.upsert_config(tripped_id, **_config_kwargs(model_id, universe_id, enabled=True))
        await repo.trip_kill_switch(tripped_id, reason="test")
        await db_session.commit()

        enabled = await repo.list_enabled()
        assert {c.account_id for c in enabled} == {enabled_id}

    async def test_excludes_live_accounts_even_if_somehow_enabled(self, db_session: AsyncSession) -> None:
        """实盘 Phase 2 —— 第二道防线,直接绕过 API 层的 422 校验从仓储
        层验证:即便某处不小心给实盘账户建了一份"启用"的配置,`list_
        enabled` 自己也必须把它挡在外面,不能只靠 API 层那一道校验。见
        `list_enabled` 的文档字符串。"""
        user = await seed_default_user(db_session)
        model_id, universe_id = await _make_model_and_universe(db_session, user.id)
        repo = AutoTradeRepository(db_session)

        paper_id = await _make_account(db_session, user.id, "paper")
        live = await TradingRepository(db_session).create_live_account(
            user_id=user.id, name="gateio-live", exchange="gateio", settle_currency="USDT",
            margin_mode=MarginMode.CROSS, position_mode=PositionMode.ONE_WAY,
            maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        await repo.upsert_config(paper_id, **_config_kwargs(model_id, universe_id, enabled=True))
        await repo.upsert_config(live.id, **_config_kwargs(model_id, universe_id, enabled=True))
        await db_session.commit()

        enabled = await repo.list_enabled()
        assert {c.account_id for c in enabled} == {paper_id}


class TestKillSwitch:
    async def test_trip_then_reset(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        model_id, universe_id = await _make_model_and_universe(db_session, user.id)
        repo = AutoTradeRepository(db_session)
        await repo.upsert_config(account_id, **_config_kwargs(model_id, universe_id))
        await db_session.commit()

        await repo.trip_kill_switch(account_id, reason="боом")
        await db_session.commit()
        tripped = await repo.get_config(account_id)
        assert tripped is not None
        assert tripped.kill_switch_tripped is True
        assert tripped.kill_switch_reason == "боом"

        await repo.reset_kill_switch(account_id)
        await db_session.commit()
        reset = await repo.get_config(account_id)
        assert reset is not None
        assert reset.kill_switch_tripped is False
        assert reset.kill_switch_reason is None


class TestAuditRuns:
    async def test_record_run_and_list_runs_newest_first(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        model_id, universe_id = await _make_model_and_universe(db_session, user.id)
        repo = AutoTradeRepository(db_session)
        await repo.upsert_config(account_id, **_config_kwargs(model_id, universe_id))
        await db_session.commit()

        await repo.record_run(
            account_id, ts=T0, target_weights={"BTC": "1"}, achieved_weights={"BTC": "0.98"},
            skipped=[], scaled_down=None, order_count=1, error=None,
        )
        await repo.record_run(
            account_id, ts=T0 + HOUR, target_weights={}, achieved_weights={},
            skipped=[], scaled_down=None, order_count=0, error="标的池为空",
        )
        await db_session.commit()

        runs = await repo.list_runs(account_id)
        assert [r.ts for r in runs] == [T0 + HOUR, T0]
        assert runs[0].error == "标的池为空"
        assert runs[1].order_count == 1


class TestDeleteConfig:
    async def test_delete_returns_true_when_a_row_existed(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        model_id, universe_id = await _make_model_and_universe(db_session, user.id)
        repo = AutoTradeRepository(db_session)
        await repo.upsert_config(account_id, **_config_kwargs(model_id, universe_id))
        await db_session.commit()

        deleted = await repo.delete_config(account_id)
        await db_session.commit()

        assert deleted is True
        assert await repo.get_config(account_id) is None

    async def test_delete_returns_false_when_nothing_to_delete(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        assert await AutoTradeRepository(db_session).delete_config(account_id) is False
