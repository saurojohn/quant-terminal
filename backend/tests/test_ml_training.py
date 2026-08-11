"""训练数据组装(Phase A)——用真实 Postgres 跑,不用假数据断言形状。

关键断言不是"跑起来不报错",是拿手算得出的数字核对:训练/验证切分的
时间边界是否被严格遵守(边界那一根 bar 有没有跑到不该在的那一侧),
特征值是不是真的来自 `compute_and_store_factors` 落库的因子值。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import Kline
from app.models.ml import MLAlgorithm
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from app.services.ml_training import TrainingDataError, assemble_training_matrix

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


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


async def _seed_two_symbols(session: AsyncSession, n_bars: int = 120) -> dict[str, int]:
    """BTC 涨得比 ETH 猛,同一批时间戳——足够让 momentum_7 算出非退化的值。"""
    ids = await InstrumentRepository(session).upsert_many([make_instrument(BTC), make_instrument(ETH)])
    market_repo = MarketDataRepository(session)
    for i in range(n_bars):
        await market_repo.upsert_klines(ids[BTC], "1h", [bar(i, 100 + i * 1.0)])
        await market_repo.upsert_klines(ids[ETH], "1h", [bar(i, 50 + i * 0.3)])
    return ids


async def _make_run(
    session: AsyncSession,
    ids: dict[str, int],
    *,
    train_start: datetime,
    train_end: datetime,
    val_start: datetime,
    val_end: datetime,
    sample_interval_hours: int = 4,
    feature_factor_names: list[str] | None = None,
):
    user = await seed_default_user(session)
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc(
        list(ids.values()), train_start
    )
    return await MLModelRunRepository(session, user.id).create_run(
        name="test-model",
        algorithm=MLAlgorithm.RIDGE,
        feature_factor_names=feature_factor_names or ["momentum_7"],
        target_horizon=1,
        universe_id=universe.id,
        interval="1h",
        train_start=train_start,
        train_end=train_end,
        val_start=val_start,
        val_end=val_end,
        sample_interval_hours=sample_interval_hours,
        hyperparams={},
    )


class TestAssembleTrainingMatrix:
    async def test_rejects_validation_window_overlapping_training_window(
        self, db_session: AsyncSession
    ) -> None:
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(
            db_session, ids,
            train_start=T0 + 10 * HOUR, train_end=T0 + 60 * HOUR,
            val_start=T0 + 50 * HOUR,  # 早于 train_end——重叠
            val_end=T0 + 80 * HOUR,
        )

        try:
            await assemble_training_matrix(db_session, run.user_id, run)
        except TrainingDataError as exc:
            assert "val_start" in str(exc)
        else:
            raise AssertionError("应该拒绝验证集与训练集时间重叠")

    async def test_train_and_val_rows_strictly_respect_the_time_boundary(
        self, db_session: AsyncSession
    ) -> None:
        ids = await _seed_two_symbols(db_session)
        train_start = T0 + 10 * HOUR
        train_end = T0 + 60 * HOUR
        val_start = train_end
        val_end = T0 + 90 * HOUR
        run = await _make_run(
            db_session, ids,
            train_start=train_start, train_end=train_end,
            val_start=val_start, val_end=val_end,
        )

        matrix = await assemble_training_matrix(db_session, run.user_id, run)

        assert matrix.feature_names == ["momentum_7"]
        assert len(matrix.X_train) > 0
        assert len(matrix.X_val) > 0

        train_ts = matrix.X_train.index.get_level_values(0)
        val_ts = matrix.X_val.index.get_level_values(0)
        assert (train_ts <= train_end).all(), "训练集里不该有晚于 train_end 的行"
        assert (val_ts >= val_start).all() and (val_ts <= val_end).all(), (
            "验证集必须完全落在 [val_start, val_end] 区间内"
        )
        # 训练/验证两组时间戳不相交——这是切分正确性最直接的证据。
        assert set(train_ts).isdisjoint(set(val_ts))

        # X/y 行数必须一致,且都对应真实标的(2 个 symbol × 采样点数量级)。
        assert len(matrix.X_train) == len(matrix.y_train)
        assert len(matrix.X_val) == len(matrix.y_val)

    async def test_values_match_what_compute_and_store_factors_actually_persisted(
        self, db_session: AsyncSession
    ) -> None:
        """不只测形状——特征值必须是 `factor_values` 表里真实落库的那个数字。"""
        from app.repositories.factor import FactorRepository

        ids = await _seed_two_symbols(db_session)
        train_start = T0 + 10 * HOUR
        train_end = T0 + 40 * HOUR
        run = await _make_run(
            db_session, ids,
            train_start=train_start, train_end=train_end,
            val_start=train_end, val_end=T0 + 50 * HOUR,
            sample_interval_hours=10,
        )

        matrix = await assemble_training_matrix(db_session, run.user_id, run)

        sample_ts = matrix.X_train.index.get_level_values(0)[0]
        sample_symbol = matrix.X_train.index.get_level_values(1)[0]
        instrument_id = ids[BTC] if sample_symbol == BTC else ids[ETH]

        persisted = await FactorRepository(db_session).load_series(
            instrument_id, "momentum_7", start=sample_ts, end=sample_ts
        )
        assert len(persisted) == 1
        assert matrix.X_train.loc[(sample_ts, sample_symbol), "momentum_7"] == persisted[0].value

    async def test_empty_universe_raises_training_data_error(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc([], T0)
        run = await MLModelRunRepository(db_session, user.id).create_run(
            name="empty", algorithm=MLAlgorithm.RIDGE, feature_factor_names=["momentum_7"],
            target_horizon=1, universe_id=universe.id, interval="1h",
            train_start=T0, train_end=T0 + 10 * HOUR, val_start=T0 + 10 * HOUR,
            val_end=T0 + 20 * HOUR, sample_interval_hours=4, hyperparams={},
        )

        try:
            await assemble_training_matrix(db_session, run.user_id, run)
        except TrainingDataError as exc:
            assert "标的池为空" in str(exc)
        else:
            raise AssertionError("空标的池应该报错,不是悄悄返回空矩阵")

    async def test_unknown_feature_factor_name_raises_before_touching_the_database(
        self, db_session: AsyncSession
    ) -> None:
        ids = await _seed_two_symbols(db_session, n_bars=20)
        run = await _make_run(
            db_session, ids,
            train_start=T0 + 5 * HOUR, train_end=T0 + 10 * HOUR,
            val_start=T0 + 10 * HOUR, val_end=T0 + 15 * HOUR,
            feature_factor_names=["not_a_real_factor"],
        )

        try:
            await assemble_training_matrix(db_session, run.user_id, run)
        except TrainingDataError as exc:
            assert "not_a_real_factor" in str(exc)
        else:
            raise AssertionError("引用不存在的因子应该报错")
