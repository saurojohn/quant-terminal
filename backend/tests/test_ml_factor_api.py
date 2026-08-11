"""ML 因子接入选股/因子分析 API 的端到端验证(Phase B)。

不经过真的 arq worker——直接调 `_execute_training` + repo 把一个模型标记
为 COMPLETED,模拟"训练任务已经跑完"这个前提(与 `test_worker_train_model.py`
/`test_factor_lookup.py` 同一个理由:`train_model()` 那层状态机绑定的是
真实开发库连接,不能在 pytest 事务性夹具里跑)。这里验证的重点是
`/api/factors`/`/api/screener`/`/api/factor-eval` 能不能真的把训练出来的
模型当成普通因子用——真实预测数字,不是训练管线本身。
"""

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.factors import _session
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import Kline
from app.main import app
from app.models.ml import MLAlgorithm
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from app.worker import _execute_training

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
EXCHANGE = "gateio"
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


@pytest.fixture(autouse=True)
def _isolated_artifact_dir(tmp_path, monkeypatch):
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("MODEL_ARTIFACT_DIR", str(tmp_path / "ml_models"))
    yield
    get_settings.cache_clear()


def make_instrument(symbol: str) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange=EXCHANGE, symbol=symbol, raw_symbol=f"{base}_USDT",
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


@pytest.fixture
async def client(db_session: AsyncSession):
    async def override() -> AsyncSession:
        return db_session

    app.dependency_overrides[_session] = override
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(_session, None)


async def _seed_trained_model(session: AsyncSession) -> tuple[int, int]:
    """返回 `(universe_id, model_id)`——一个真实训练完成、状态为 COMPLETED
    的模型,特征只用 `momentum_7`,好让预测在两个标的上都算得出真实数字
    (120 根 bar,远超 lookback=7)。
    """
    ids = await InstrumentRepository(session).upsert_many([make_instrument(BTC), make_instrument(ETH)])
    market_repo = MarketDataRepository(session)
    for i in range(120):
        await market_repo.upsert_klines(ids[BTC], "1h", [bar(i, 100 + i * 1.0)])
        await market_repo.upsert_klines(ids[ETH], "1h", [bar(i, 50 + i * 0.3)])

    user = await seed_default_user(session)
    train_start = T0 + 10 * HOUR
    train_end = T0 + 60 * HOUR
    val_end = T0 + 90 * HOUR
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc(
        list(ids.values()), train_start
    )
    repo = MLModelRunRepository(session, user.id)
    run = await repo.create_run(
        name="api-test", algorithm=MLAlgorithm.RIDGE,
        feature_factor_names=["momentum_7"], target_horizon=1,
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
    return universe.id, run.id


class TestListFactorsIncludesMLModels:
    async def test_completed_model_shows_up_as_a_factor(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        _, model_id = await _seed_trained_model(db_session)

        response = await client.get("/api/factors")
        assert response.status_code == 200
        names = {f["name"] for f in response.json()}
        assert f"ml_model_{model_id}" in names


class TestScreenerWithMLFactor:
    async def test_sorts_by_real_model_predictions(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id, model_id = await _seed_trained_model(db_session)
        factor_name = f"ml_model_{model_id}"

        response = await client.post(
            "/api/screener",
            json={
                "universe_id": universe_id,
                "ts": (T0 + 90 * HOUR).isoformat(),
                "sort": {"factor_name": factor_name, "descending": True},
            },
        )

        assert response.status_code == 200, response.text
        results = response.json()["results"]
        assert len(results) == 2, "BTC/ETH 两个标的的动量特征都算得出来,不该有一个因为缺特征被跳过"
        for item in results:
            value = item["factors"][factor_name]["value"]
            assert not math.isnan(value), "必须是真实预测值,不是 NaN"

    async def test_unknown_ml_model_id_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id, _ = await _seed_trained_model(db_session)

        response = await client.post(
            "/api/screener",
            json={
                "universe_id": universe_id,
                "ts": (T0 + 90 * HOUR).isoformat(),
                "sort": {"factor_name": "ml_model_999999", "descending": True},
            },
        )
        assert response.status_code == 422


class TestFactorEvalWithMLFactor:
    async def test_evaluates_a_real_trained_model(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id, model_id = await _seed_trained_model(db_session)

        response = await client.post(
            "/api/factor-eval",
            json={
                "factor_name": f"ml_model_{model_id}",
                "universe_id": universe_id,
                "start": (T0 + 10 * HOUR).isoformat(),
                "end": (T0 + 90 * HOUR).isoformat(),
                "sample_interval_hours": 10,
                "horizon": 1,
            },
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["factor_name"] == f"ml_model_{model_id}"
        assert "ic_summary" in body

    async def test_unknown_ml_model_id_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id, _ = await _seed_trained_model(db_session)

        response = await client.post(
            "/api/factor-eval",
            json={
                "factor_name": "ml_model_999999",
                "universe_id": universe_id,
                "start": (T0 + 10 * HOUR).isoformat(),
                "end": (T0 + 90 * HOUR).isoformat(),
            },
        )
        assert response.status_code == 422
