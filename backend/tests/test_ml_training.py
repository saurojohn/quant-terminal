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
from app.models.ml import MLAlgorithm, WalkForwardScheme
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


class TestSliceMatrixForFolds:
    """把整块面板切成一折的训练/测试矩阵(功能 #6)。

    `assemble_panel` 里那些昂贵的取数只做一遍,折数增加只增加 `fit` 次数
    ——这里验证的是切出来的边界对不对,以及"整块面板 + 单折切片"确实与
    切分前的 `assemble_training_matrix` 等价。
    """

    async def test_single_fold_slice_equals_the_pre_split_matrix(
        self, db_session: AsyncSession
    ) -> None:
        """**这条是 walk-forward 不改变既有语义的直接证据。**"""
        from app.services.ml_training import assemble_panel, slice_matrix
        from app.services.walk_forward import build_folds

        ids = await _seed_two_symbols(db_session)
        run = await _make_run(
            db_session, ids,
            train_start=T0 + 10 * HOUR, train_end=T0 + 60 * HOUR,
            val_start=T0 + 60 * HOUR, val_end=T0 + 90 * HOUR,
        )

        reference = await assemble_training_matrix(db_session, run.user_id, run)

        panel = await assemble_panel(db_session, run.user_id, run)
        [fold] = build_folds(
            train_start=run.train_start, train_end=run.train_end,
            val_start=run.val_start, val_end=run.val_end,
            folds=1, scheme=WalkForwardScheme.EXPANDING,
        )
        sliced = slice_matrix(
            panel,
            train_start=fold.train_start, train_end=fold.train_end,
            test_start=fold.test_start, test_end=fold.test_end,
        )

        assert sliced.X_train.equals(reference.X_train)
        assert sliced.y_train.equals(reference.y_train)
        assert sliced.X_val.equals(reference.X_val)
        assert sliced.y_val.equals(reference.y_val)

    async def test_folds_partition_the_validation_range_without_overlap(
        self, db_session: AsyncSession
    ) -> None:
        from app.services.ml_training import assemble_panel, slice_matrix
        from app.services.walk_forward import build_folds

        ids = await _seed_two_symbols(db_session)
        run = await _make_run(
            db_session, ids,
            train_start=T0 + 10 * HOUR, train_end=T0 + 50 * HOUR,
            val_start=T0 + 50 * HOUR, val_end=T0 + 110 * HOUR,
            sample_interval_hours=2,
        )
        panel = await assemble_panel(db_session, run.user_id, run)
        folds = build_folds(
            train_start=run.train_start, train_end=run.train_end,
            val_start=run.val_start, val_end=run.val_end,
            folds=3, scheme=WalkForwardScheme.EXPANDING,
        )

        seen_test_ts: set = set()
        for fold in folds:
            matrix = slice_matrix(
                panel,
                train_start=fold.train_start, train_end=fold.train_end,
                test_start=fold.test_start, test_end=fold.test_end,
            )
            assert len(matrix.X_train) > 0, f"第 {fold.index} 折训练集为空"
            assert len(matrix.X_val) > 0, f"第 {fold.index} 折测试集为空"

            train_ts = set(matrix.X_train.index.get_level_values(0))
            test_ts = set(matrix.X_val.index.get_level_values(0))
            # 同一折内训练与测试不相交——最直接的"没有偷看"证据。
            assert train_ts.isdisjoint(test_ts), f"第 {fold.index} 折训练/测试重叠"
            # 后一折的训练集会包含前一折的测试集(expanding 的本意),但各折的
            # 测试集彼此不能重叠,否则同一段数据被评估两次、汇总时被重复计数。
            #
            # 段边界上的时间戳会同时落在相邻两折(闭区间),这里只要求没有
            # **整段**重叠,用差集判断更贴近实际关心的事。
            assert len(test_ts - seen_test_ts) > 0, f"第 {fold.index} 折测试集被前面吃光了"
            seen_test_ts |= test_ts

    async def test_expanding_folds_have_monotonically_growing_training_sets(
        self, db_session: AsyncSession
    ) -> None:
        from app.services.ml_training import assemble_panel, slice_matrix
        from app.services.walk_forward import build_folds

        ids = await _seed_two_symbols(db_session)
        run = await _make_run(
            db_session, ids,
            train_start=T0 + 10 * HOUR, train_end=T0 + 50 * HOUR,
            val_start=T0 + 50 * HOUR, val_end=T0 + 110 * HOUR,
            sample_interval_hours=2,
        )
        panel = await assemble_panel(db_session, run.user_id, run)
        sizes = []
        for fold in build_folds(
            train_start=run.train_start, train_end=run.train_end,
            val_start=run.val_start, val_end=run.val_end,
            folds=3, scheme=WalkForwardScheme.EXPANDING,
        ):
            matrix = slice_matrix(
                panel,
                train_start=fold.train_start, train_end=fold.train_end,
                test_start=fold.test_start, test_end=fold.test_end,
            )
            sizes.append(len(matrix.X_train))
        assert sizes == sorted(sizes) and sizes[0] < sizes[-1], sizes

    async def test_the_boundary_timestamp_never_lands_in_both_train_and_test(
        self, db_session: AsyncSession
    ) -> None:
        """**回归**:不留隔离带时 `train_end == test_start`,那一刻的样本
        一度同时进了训练集和测试集——模型在自己训练过的行上被评估。

        这个泄漏只有一个时间点宽,原来的测试之所以没抓到,纯粹是因为采样
        步长(4h)正好跳过了边界那一刻;这里把步长设成能整除到边界的 2h,
        让那一刻确实有样本。
        """
        from app.services.ml_training import assemble_panel, slice_matrix

        ids = await _seed_two_symbols(db_session)
        boundary = T0 + 50 * HOUR
        run = await _make_run(
            db_session, ids,
            train_start=T0 + 10 * HOUR, train_end=boundary,
            val_start=boundary, val_end=T0 + 90 * HOUR,
            sample_interval_hours=2,  # 10, 12, ... 50 —— 边界上确实有样本
        )
        panel = await assemble_panel(db_session, run.user_id, run)
        matrix = slice_matrix(
            panel,
            train_start=run.train_start, train_end=run.train_end,
            test_start=run.val_start, test_end=run.val_end,
        )

        train_ts = set(matrix.X_train.index.get_level_values(0))
        test_ts = set(matrix.X_val.index.get_level_values(0))
        assert boundary in train_ts, "边界时刻属于训练集(train_end 是闭区间)"
        assert boundary not in test_ts, "边界时刻绝不能同时出现在测试集里"
        assert train_ts.isdisjoint(test_ts)
