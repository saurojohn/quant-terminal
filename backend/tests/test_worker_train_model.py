"""训练任务的核心执行逻辑(Phase A)——直接调 `app.worker._execute_training`,
不经过 `train_model()` 那层状态机包装。

与 `test_backtest_api.py::TestWorkerExecute*` 同一个理由:`train_model()`
自己会用 `get_sessionmaker()` 开全新连接,那绑定的是真实开发库而不是
`db_session` 这个事务性测试库(`conftest.py` 的隔离机制只作用于同一个
fixture 提供的连接),在 pytest 进程里直接跑 `train_model()` 会写脏开发库。
`_execute_training` 接受注入的 `session`,天然可测;`train_model()` 那层
状态机包装(PENDING→RUNNING→COMPLETED/FAILED)留给真实环境的手工验证
(与 arq worker 一起跑,见 tasks/todo.md 的实测发现)。
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

import app.worker as worker_module
from app.models.ml import MLModelResult as _MLModelResultUnused  # noqa: F401
from app.models.ml import MLModelRun as MLModelRunRow
from app.models.ml import MLModelStatus


def _fixed(session):
    """把 `get_sessionmaker()` 换成"永远交出这个测试 session"的假工厂——
    cron 自己开 session 的话会连到真实开发库,绕过测试事务。"""

    @asynccontextmanager
    async def _cm():
        yield session

    return lambda: _cm()


from itertools import pairwise
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import Kline
from app.models.ml import MLAlgorithm, WalkForwardScheme
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from app.worker import _execute_training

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


@pytest.fixture(autouse=True)
def _isolated_artifact_dir(tmp_path, monkeypatch):
    """训练会真的往磁盘写 `.joblib` 文件——重定向到 pytest 的临时目录,
    不污染 `model_artifact_dir` 配置指向的真实目录,测试结束由 `tmp_path`
    自动清理。

    **这里曾经有一个模块级 `teardown_module()` 额外 `shutil.rmtree(
    "./data/ml_models")` 当"双保险"——实测发现这个双保险本身就是 bug**:
    `model_artifact_dir` 的默认值(`app/config.py`)字面上就是
    `"./data/ml_models"`,这台开发机在这个目录下真的跑过 Phase A 的
    live 验证(`uv run uvicorn`/`arq` 对着真实开发库),产出过一个真实的
    `.joblib` 文件。这条"双保险"清理的从来不是测试自己的临时目录(那个
    早就在 `MODEL_ARTIFACT_DIR` monkeypatch 下指到 `tmp_path` 了),而是
    这条硬编码路径字面撞上生产默认值——`uv run pytest` 跑完顺手把开发
    环境里那个真实模型的产出文件删掉了。已经删掉,不再保留。
    """
    get_settings.cache_clear()
    monkeypatch.setenv("MODEL_ARTIFACT_DIR", str(tmp_path / "ml_models"))
    yield
    get_settings.cache_clear()


async def _seed_two_symbols(session: AsyncSession, n_bars: int = 120) -> dict[str, int]:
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
    algorithm: MLAlgorithm = MLAlgorithm.RIDGE,
    hyperparams: dict | None = None,
    walk_forward_folds: int = 1,
    walk_forward_scheme: WalkForwardScheme = WalkForwardScheme.EXPANDING,
):
    user = await seed_default_user(session)
    train_start = T0 + 10 * HOUR
    train_end = T0 + 60 * HOUR
    val_end = T0 + 90 * HOUR
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc(
        list(ids.values()), train_start
    )
    return await MLModelRunRepository(session, user.id).create_run(
        name="test-model", algorithm=algorithm,
        feature_factor_names=["momentum_7", "rsi_14"], target_horizon=1,
        universe_id=universe.id, interval="1h",
        train_start=train_start, train_end=train_end,
        val_start=train_end, val_end=val_end,
        sample_interval_hours=4, hyperparams=hyperparams or {},
        walk_forward_folds=walk_forward_folds, walk_forward_scheme=walk_forward_scheme,
    )


class TestExecuteTraining:
    async def test_produces_a_complete_result_payload_and_a_real_artifact_file(
        self, db_session: AsyncSession
    ) -> None:
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(db_session, ids)

        payload = await _execute_training(db_session, run)

        assert set(payload) == {
            "artifact_path", "val_metrics_json", "feature_importance_json", "ic_series_json",
            "fold_metrics_json",
        }
        assert Path(payload["artifact_path"]).is_file(), "训练完必须真的落一个 .joblib 文件"

        metrics = payload["val_metrics_json"]
        assert metrics["train_row_count"] > 0
        assert metrics["val_row_count"] > 0
        for key in ("rmse", "mae", "r2"):
            assert metrics[key] == metrics[key], f"{key} 不该是 NaN"  # NaN != NaN

        ic_summary = metrics["ic_summary"]
        assert ic_summary["sample_periods"] >= 0

        assert set(payload["feature_importance_json"]) == {"momentum_7", "rsi_14"}

    async def test_degenerate_ic_payload_round_trips_through_postgres_jsonb(
        self, db_session: AsyncSession
    ) -> None:
        """回归测试——实测发现:这个夹具只用 2 个标的(BTC/ETH),
        `compute_ic_series` 要求每个时间点至少 3 个有效标的才算 IC(见
        `evaluation.py` 里的门槛),所以 `sample_periods` 恒为 0,
        `summarize_ic` 按文档约定的退化分支返回一整包 `float('nan')`。

        之前 `_execute_training` 把这包 NaN 原样塞进 `val_metrics_json`
        直接交给 `save_result`——这一步在真实环境里用真实 arq worker 跑
        `POST /api/ml-models` 时报错:
        `asyncpg.exceptions.InvalidTextRepresentationError: Token "NaN" is
        invalid`(JSON 规范不允许裸 NaN,Postgres 的 JSONB 解析器照规范拒收)。

        之前的单测只断言 `_execute_training` 返回的内存字典,从没有真的把
        它落到 Postgres 的 JSONB 列——这正是这个 bug 能在单测全绿的情况下
        还是漏到真实环境才暴露出来的原因。这里补上完整的落库路径。
        """
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(db_session, ids)

        payload = await _execute_training(db_session, run)
        ic_summary = payload["val_metrics_json"]["ic_summary"]
        assert ic_summary["sample_periods"] == 0, "这个测试就是要复现只有 2 个标的的退化场景"
        assert ic_summary["mean"] is None, "NaN 必须在落库前就被转成 None,不是留到 DB 层炸"

        repo = MLModelRunRepository(db_session, run.user_id)
        await repo.save_result(
            run.id,
            val_metrics_json=payload["val_metrics_json"],
            feature_importance_json=payload["feature_importance_json"],
            ic_series_json=payload["ic_series_json"],
        )
        await db_session.commit()

        result = await repo.get_result(run.id)
        assert result is not None
        assert result.val_metrics_json["ic_summary"]["mean"] is None

    async def test_hist_gradient_boosting_also_produces_a_valid_artifact(
        self, db_session: AsyncSession
    ) -> None:
        """两种算法都要真的跑通,不是只验证默认的 Ridge。"""
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(db_session, ids, algorithm=MLAlgorithm.HIST_GRADIENT_BOOSTING)

        payload = await _execute_training(db_session, run)

        assert Path(payload["artifact_path"]).is_file()
        assert payload["val_metrics_json"]["val_row_count"] > 0

    async def test_bad_hyperparams_raise_an_error_not_silently_ignored(
        self, db_session: AsyncSession
    ) -> None:
        """`Ridge(**hyperparams)` 遇到不认识的参数名应该报错——用户传错了
        超参数不该被 sklearn 悄悄吃掉,变成"训练成功但配置根本没生效"。
        """
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(db_session, ids, hyperparams={"not_a_real_param": 1})

        with pytest.raises(TypeError):
            await _execute_training(db_session, run)


class TestWalkForwardTraining:
    """滚动样本外验证(功能 #6)。

    这一层要证明的是"K 折确实各训各的、各评各的",以及汇总里那两个
    walk-forward 独有的数字(离散程度、多少折为正)确实反映了逐折结果。
    """

    async def test_one_fold_per_split_each_with_its_own_windows(
        self, db_session: AsyncSession
    ) -> None:
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(db_session, ids, walk_forward_folds=3)

        payload = await _execute_training(db_session, run)
        folds = payload["fold_metrics_json"]

        assert [f["fold"] for f in folds] == [0, 1, 2]
        # 测试窗口首尾相接、覆盖整个验证区间。
        assert folds[0]["test_start"] == run.val_start.isoformat()
        assert folds[-1]["test_end"] == run.val_end.isoformat()
        for a, b in pairwise(folds):
            assert a["test_end"] == b["test_start"]

    async def test_expanding_scheme_grows_the_training_set_fold_by_fold(
        self, db_session: AsyncSession
    ) -> None:
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(
            db_session, ids, walk_forward_folds=3, walk_forward_scheme=WalkForwardScheme.EXPANDING
        )

        folds = (await _execute_training(db_session, run))["fold_metrics_json"]
        counts = [f["train_row_count"] for f in folds]
        assert counts == sorted(counts) and counts[0] < counts[-1], counts

    async def test_rolling_scheme_keeps_the_training_window_length_constant(
        self, db_session: AsyncSession
    ) -> None:
        from datetime import datetime

        ids = await _seed_two_symbols(db_session)
        run = await _make_run(
            db_session, ids, walk_forward_folds=3, walk_forward_scheme=WalkForwardScheme.ROLLING
        )

        folds = (await _execute_training(db_session, run))["fold_metrics_json"]
        lengths = {
            datetime.fromisoformat(f["train_end"]) - datetime.fromisoformat(f["train_start"])
            for f in folds
        }
        assert len(lengths) == 1, f"滚动窗口长度应当恒定,实际有 {lengths}"

    async def test_aggregate_metrics_average_the_folds_rather_than_report_one(
        self, db_session: AsyncSession
    ) -> None:
        """**汇总必须是各折的平均,不是最后一折的值。** 报最后一折等于
        又回到了"单窗口一次观测",walk-forward 就白做了。"""
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(db_session, ids, walk_forward_folds=3)

        payload = await _execute_training(db_session, run)
        folds = payload["fold_metrics_json"]
        aggregate = payload["val_metrics_json"]

        expected_rmse = sum(f["rmse"] for f in folds) / len(folds)
        assert aggregate["rmse"] == pytest.approx(expected_rmse)
        # 行数是加总而不是平均——它回答的是"一共在多少样本上评估过"。
        assert aggregate["val_row_count"] == sum(f["val_row_count"] for f in folds)

    async def test_walk_forward_provenance_is_recorded_in_the_metrics(
        self, db_session: AsyncSession
    ) -> None:
        """折数/方案/隔离带是否充分必须跟着结果一起存下来——否则半年后看到
        一个 IC 数字,没人知道它是几折算出来的、有没有泄漏。"""
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(
            db_session, ids, walk_forward_folds=2, walk_forward_scheme=WalkForwardScheme.ROLLING
        )

        wf = (await _execute_training(db_session, run))["val_metrics_json"]["walk_forward"]
        assert wf["folds"] == 2
        assert wf["scheme"] == "rolling"
        # 这个夹具里 train_end == val_start(没留隔离带),target_horizon=1
        # ——训练窗口最后一根 bar 的标签取自测试窗口内部,必须被如实记下。
        assert wf["embargo_sufficient"] is False

    async def test_a_sufficient_embargo_is_reported_as_such(
        self, db_session: AsyncSession
    ) -> None:
        ids = await _seed_two_symbols(db_session)
        user = await seed_default_user(db_session)
        universe = await UniverseRepository(db_session, user.id).get_or_create_adhoc(
            list(ids.values()), T0 + 10 * HOUR
        )
        run = await MLModelRunRepository(db_session, user.id).create_run(
            name="embargoed", algorithm=MLAlgorithm.RIDGE,
            feature_factor_names=["momentum_7", "rsi_14"], target_horizon=1,
            universe_id=universe.id, interval="1h",
            train_start=T0 + 10 * HOUR, train_end=T0 + 55 * HOUR,
            val_start=T0 + 60 * HOUR,  # 留了 5 小时 > 1 根 1h bar
            val_end=T0 + 90 * HOUR,
            sample_interval_hours=4, hyperparams={},
            walk_forward_folds=2,
        )

        wf = (await _execute_training(db_session, run))["val_metrics_json"]["walk_forward"]
        assert wf["embargo_sufficient"] is True

    async def test_single_fold_still_produces_exactly_one_fold_entry(
        self, db_session: AsyncSession
    ) -> None:
        """单折不是"关闭 walk-forward",是"只有一折"——`fold_metrics_json`
        照样有内容,前端不需要为它准备一条 None 分支。"""
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(db_session, ids, walk_forward_folds=1)

        payload = await _execute_training(db_session, run)
        assert len(payload["fold_metrics_json"]) == 1
        assert payload["val_metrics_json"]["walk_forward"]["folds"] == 1
        # 一个数没有离散程度可言——填 0 会假装它很稳定。
        assert payload["val_metrics_json"]["ic_mean_std"] is None


class TestSweepStaleJobs:
    """僵尸 `RUNNING` 行的清扫。

    `run_backtest`/`train_model` 都是"先标 RUNNING、跑完再标终态"。worker 在
    中间被 kill(部署、OOM、Ctrl-C)时那一行就永远停在 RUNNING——前端一直
    转圈,用户既等不到结果也看不到失败原因。**实际发生过:一个训练任务卡在
    RUNNING 六天。**
    """

    async def _make_running_model(
        self, session: AsyncSession, ids: dict[str, int], *, age: timedelta
    ) -> int:
        run = await _make_run(session, ids)
        await MLModelRunRepository(session, run.user_id).mark_running(run.id)
        # `created_at` 是 server_default,建完之后才能改。
        await session.execute(
            text("UPDATE ml_models SET created_at = :ts WHERE id = :id"),
            {"ts": datetime.now(UTC) - age, "id": run.id},
        )
        await session.flush()
        return int(run.id)

    async def test_an_old_running_row_is_marked_failed(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = await _seed_two_symbols(db_session)
        model_id = await self._make_running_model(db_session, ids, age=timedelta(days=6))
        monkeypatch.setattr(worker_module, "get_sessionmaker", lambda: _fixed(db_session))

        await worker_module.sweep_stale_jobs({})

        row = await db_session.get(MLModelRunRow, model_id)
        assert row is not None
        assert row.status is MLModelStatus.FAILED
        # 失败原因必须说明是"进程中断"而不是"计算失败"——两者的下一步动作
        # 完全不同(重跑 vs 改配置)。
        assert "进程中断" in (row.error or "")

    async def test_a_freshly_started_run_is_left_alone(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**没有年龄门槛就会误杀正在跑的任务。** 与实盘那侧
        `_SUBMITTING_GIVE_UP_AFTER` 是同一条约束。"""
        ids = await _seed_two_symbols(db_session)
        model_id = await self._make_running_model(db_session, ids, age=timedelta(minutes=1))
        monkeypatch.setattr(worker_module, "get_sessionmaker", lambda: _fixed(db_session))

        await worker_module.sweep_stale_jobs({})

        row = await db_session.get(MLModelRunRow, model_id)
        assert row is not None
        assert row.status is MLModelStatus.RUNNING, "刚起步的任务不该被清掉"

    async def test_completed_rows_are_untouched(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """只清 RUNNING。终态行再老也不该被动。"""
        ids = await _seed_two_symbols(db_session)
        run = await _make_run(db_session, ids)
        repo = MLModelRunRepository(db_session, run.user_id)
        await repo.mark_completed(run.id, artifact_path="/tmp/x.joblib", finished_at=T0)
        await db_session.execute(
            text("UPDATE ml_models SET created_at = :ts WHERE id = :id"),
            {"ts": datetime.now(UTC) - timedelta(days=30), "id": run.id},
        )
        await db_session.flush()
        monkeypatch.setattr(worker_module, "get_sessionmaker", lambda: _fixed(db_session))

        await worker_module.sweep_stale_jobs({})

        row = await db_session.get(MLModelRunRow, run.id)
        assert row is not None
        assert row.status is MLModelStatus.COMPLETED
