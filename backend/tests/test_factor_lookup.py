"""因子动态解析(Phase B)——`resolve_factor`/`resolve_all_factors` 是整条
ML 因子链路里唯一的越权把关点(见 `app/services/factor_lookup.py` 模块
文档字符串)。这里用一个真实训练出来的模型(不是 mock)+ 两个真实用户
验证:自己训练完成的模型能当因子用,别人训练的模型连"存在"都读不出来,
还没训完的模型同样读不出来。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import Kline
from app.factors.ml import MLFactor
from app.factors.registry import UnknownFactorError
from app.models.ml import MLAlgorithm
from app.models.user import User
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from app.services.factor_lookup import resolve_all_factors, resolve_factor
from app.worker import _execute_training

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


@pytest.fixture(autouse=True)
def _isolated_artifact_dir(tmp_path, monkeypatch):
    """与 `test_worker_train_model.py` 同一个理由:这里也要真的跑一次
    `_execute_training` 产出真实 `.joblib` 文件,不能污染真实的
    `model_artifact_dir`。"""
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("MODEL_ARTIFACT_DIR", str(tmp_path / "ml_models"))
    yield
    get_settings.cache_clear()


def make_instrument(symbol: str) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange="gateio", symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


def bar(i: int, close: float) -> Kline:
    p = Decimal(str(round(close, 4)))
    return Kline(
        open_time=T0 + i * HOUR, open=p, high=p, low=p, close=p,
        volume=Decimal(100), quote_volume=p * 100, trades=1,
    )


async def _seed_two_symbols(session: AsyncSession) -> dict[str, int]:
    ids = await InstrumentRepository(session).upsert_many([make_instrument(BTC), make_instrument(ETH)])
    market_repo = MarketDataRepository(session)
    for i in range(120):
        await market_repo.upsert_klines(ids[BTC], "1h", [bar(i, 100 + i * 1.0)])
        await market_repo.upsert_klines(ids[ETH], "1h", [bar(i, 50 + i * 0.3)])
    return ids


async def _make_second_user(session: AsyncSession, email: str) -> User:
    user = User(email=email, password_hash="unset")
    session.add(user)
    await session.flush()
    return user


async def _train_a_real_model(session: AsyncSession, owner_id: int, ids: dict[str, int]) -> int:
    """跑一次真实训练(复用 Phase A 的 `_execute_training`),返回训完的
    `model_id`——不用 mock/假模型,`resolve_factor` 拿到的 `MLFactor` 必须
    真的能预测出数字,不只是结构对得上。
    """
    train_start = T0 + 10 * HOUR
    train_end = T0 + 60 * HOUR
    val_end = T0 + 90 * HOUR
    universe = await UniverseRepository(session, owner_id).get_or_create_adhoc(
        list(ids.values()), train_start
    )
    repo = MLModelRunRepository(session, owner_id)
    run = await repo.create_run(
        name="lookup-test", algorithm=MLAlgorithm.RIDGE,
        feature_factor_names=["momentum_7", "rsi_14"], target_horizon=1,
        universe_id=universe.id, interval="1h",
        train_start=train_start, train_end=train_end,
        val_start=train_end, val_end=val_end,
        sample_interval_hours=4, hyperparams={},
    )
    payload = await _execute_training(session, run)
    await repo.save_result(
        run.id,
        val_metrics_json=payload["val_metrics_json"],
        feature_importance_json=payload["feature_importance_json"],
        ic_series_json=payload["ic_series_json"],
    )
    await repo.mark_completed(run.id, artifact_path=payload["artifact_path"], finished_at=datetime.now(UTC))
    await session.commit()
    return run.id


class TestResolveFactor:
    async def test_resolves_a_known_static_factor_by_name(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        factor = await resolve_factor(db_session, user.id, "momentum_7")
        assert factor.name == "momentum_7"

    async def test_unknown_name_raises(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        with pytest.raises(UnknownFactorError):
            await resolve_factor(db_session, user.id, "not_a_real_factor")

    async def test_owner_resolves_their_own_completed_model_as_an_ml_factor(
        self, db_session: AsyncSession
    ) -> None:
        owner = await seed_default_user(db_session)
        ids = await _seed_two_symbols(db_session)
        model_id = await _train_a_real_model(db_session, owner.id, ids)

        factor = await resolve_factor(db_session, owner.id, f"ml_model_{model_id}")

        assert isinstance(factor, MLFactor)
        assert factor.name == f"ml_model_{model_id}"
        assert factor.feature_factor_names == ("momentum_7", "rsi_14")

    async def test_a_different_user_cannot_resolve_someone_elses_model(
        self, db_session: AsyncSession
    ) -> None:
        owner = await seed_default_user(db_session)
        stranger = await _make_second_user(db_session, "stranger@example.com")
        ids = await _seed_two_symbols(db_session)
        model_id = await _train_a_real_model(db_session, owner.id, ids)

        # 必须是"未知因子",不是别的异常类型——不能借着异常类型的差异
        # 间接告诉调用方"这个 id 其实存在,只是不归你"。
        with pytest.raises(UnknownFactorError):
            await resolve_factor(db_session, stranger.id, f"ml_model_{model_id}")

    async def test_a_pending_untrained_model_is_not_resolvable_even_by_its_owner(
        self, db_session: AsyncSession
    ) -> None:
        owner = await seed_default_user(db_session)
        ids = await _seed_two_symbols(db_session)
        universe = await UniverseRepository(db_session, owner.id).get_or_create_adhoc(
            list(ids.values()), T0
        )
        run = await MLModelRunRepository(db_session, owner.id).create_run(
            name="never-trained", algorithm=MLAlgorithm.RIDGE,
            feature_factor_names=["momentum_7"], target_horizon=1,
            universe_id=universe.id, interval="1h",
            train_start=T0, train_end=T0 + 10 * HOUR, val_start=T0 + 10 * HOUR,
            val_end=T0 + 20 * HOUR, sample_interval_hours=4, hyperparams={},
        )
        await db_session.commit()

        with pytest.raises(UnknownFactorError):
            await resolve_factor(db_session, owner.id, f"ml_model_{run.id}")


class TestResolveAllFactorsIsResilientToOneBrokenModel:
    async def test_a_completed_model_with_a_missing_artifact_file_is_skipped_not_a_crash(
        self, db_session: AsyncSession, tmp_path
    ) -> None:
        """回归测试——实测复现过:`status=COMPLETED` 只是 DB 里的一行,
        不保证磁盘上的 `.joblib` 文件真的还在(这次是测试套件自己的一个
        清理 bug 删的,已在 `test_worker_train_model.py` 修复;生产环境里
        也可能是运维误删、卷迁移)。如果 `resolve_all_factors` 遇到一个
        文件读不出来的模型就整体报错,这个用户会连内核静态因子都看不到,
        `/api/factors` 直接 500——这是"一个坏模型拖垮全部因子可见性"的
        真实故障模式,不是臆造的场景。
        """
        owner = await seed_default_user(db_session)
        ids = await _seed_two_symbols(db_session)
        universe = await UniverseRepository(db_session, owner.id).get_or_create_adhoc(
            list(ids.values()), T0
        )
        repo = MLModelRunRepository(db_session, owner.id)
        run = await repo.create_run(
            name="broken-artifact", algorithm=MLAlgorithm.RIDGE,
            feature_factor_names=["momentum_7"], target_horizon=1,
            universe_id=universe.id, interval="1h",
            train_start=T0, train_end=T0 + 10 * HOUR, val_start=T0 + 10 * HOUR,
            val_end=T0 + 20 * HOUR, sample_interval_hours=4, hyperparams={},
        )
        # 状态标成 COMPLETED,但故意指向一个不存在的文件——模拟"DB 说训完
        # 了,磁盘上的产出却不见了"这个具体的不一致场景。
        await repo.mark_completed(
            run.id, artifact_path=str(tmp_path / "does-not-exist.joblib"),
            finished_at=datetime.now(UTC),
        )
        await db_session.commit()

        factors = await resolve_all_factors(db_session, owner.id)
        names = {f.name for f in factors}

        assert f"ml_model_{run.id}" not in names, "读不出来的模型不该出现在列表里"
        assert "momentum_7" in names, "一个坏模型不该连带打断内核静态因子的可见性"


class TestResolveAllFactors:
    async def test_includes_the_owners_completed_model_alongside_static_factors(
        self, db_session: AsyncSession
    ) -> None:
        owner = await seed_default_user(db_session)
        ids = await _seed_two_symbols(db_session)
        model_id = await _train_a_real_model(db_session, owner.id, ids)

        factors = await resolve_all_factors(db_session, owner.id)
        names = {f.name for f in factors}

        assert f"ml_model_{model_id}" in names
        assert "momentum_7" in names, "内核静态因子不该因为多了 ML 因子就消失"

    async def test_does_not_leak_another_users_model_into_the_list(
        self, db_session: AsyncSession
    ) -> None:
        owner = await seed_default_user(db_session)
        stranger = await _make_second_user(db_session, "stranger-list@example.com")
        ids = await _seed_two_symbols(db_session)
        model_id = await _train_a_real_model(db_session, owner.id, ids)

        factors = await resolve_all_factors(db_session, stranger.id)
        names = {f.name for f in factors}

        assert f"ml_model_{model_id}" not in names
        assert "momentum_7" in names, "陌生人依然应该看到全部内核静态因子"
