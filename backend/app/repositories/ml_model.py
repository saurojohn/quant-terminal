"""ML 模型训练任务与结果的仓储。

与 `app.repositories.backtest.BacktestRunRepository` 同一个设计:`MLModelRun`
有 `user_id`,走 `ScopedRepository`;`MLModelResult` 没有(主键就是
`model_id`,归属通过外键间接经 `MLModelRun` 判定),读写方法直接写在这个
仓储里。
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models.ml import MLAlgorithm, MLModelRun, MLModelStatus, MLModelSweep, WalkForwardScheme
from app.models.ml import MLModelResult as MLModelResultRow
from app.repositories.base import ScopedRepository

DEFAULT_LIST_LIMIT = 50


class MLModelRunRepository(ScopedRepository[MLModelRun]):
    model = MLModelRun

    async def create_run(
        self,
        *,
        name: str,
        algorithm: MLAlgorithm,
        feature_factor_names: list[str],
        target_horizon: int,
        universe_id: int,
        interval: str,
        train_start: datetime,
        train_end: datetime,
        val_start: datetime,
        val_end: datetime,
        sample_interval_hours: int,
        hyperparams: dict[str, Any],
        walk_forward_folds: int = 1,
        walk_forward_scheme: WalkForwardScheme = WalkForwardScheme.EXPANDING,
        sweep_id: int | None = None,
    ) -> MLModelRun:
        run = MLModelRun(
            user_id=self.user_id,
            name=name,
            algorithm=algorithm,
            feature_factor_names=feature_factor_names,
            target_horizon=target_horizon,
            universe_id=universe_id,
            interval=interval,
            train_start=train_start,
            train_end=train_end,
            val_start=val_start,
            val_end=val_end,
            sample_interval_hours=sample_interval_hours,
            hyperparams=hyperparams,
            walk_forward_folds=walk_forward_folds,
            walk_forward_scheme=walk_forward_scheme,
            sweep_id=sweep_id,
            status=MLModelStatus.PENDING,
        )
        self.session.add(run)
        await self.session.flush()
        return run

    async def list_runs(self, *, limit: int = DEFAULT_LIST_LIMIT) -> Sequence[MLModelRun]:
        """模型列表页用。**排除属于某次超参搜索的网格点**——一次 3×3 的搜索
        会产出 9 行,几次之后列表就全是它们了,而列表的读者要找的是"我训练
        过哪些模型",不是"某次搜索的第 7 个网格点"。搜索的网格点从搜索详情
        页看(与 `BacktestRunRepository.list_runs` 同一处理)。"""
        result = await self.session.execute(
            select(MLModelRun)
            .where(MLModelRun.user_id == self.user_id, MLModelRun.sweep_id.is_(None))
            .order_by(MLModelRun.created_at.desc())
            .limit(limit)
        )
        return result.scalars().all()

    async def list_completed(self) -> Sequence[MLModelRun]:
        """给因子动态解析层(`app.services.factor_lookup`)用——该用户名下
        所有可以当因子用的模型,只有训练成功的才算数。"""
        result = await self.session.execute(
            select(MLModelRun).where(
                MLModelRun.user_id == self.user_id, MLModelRun.status == MLModelStatus.COMPLETED
            )
        )
        return result.scalars().all()

    async def list_stale_running(self, older_than: datetime) -> Sequence[MLModelRun]:
        """`RUNNING` 且已经跑了太久的训练任务(僵尸行)。

        **不跨用户过滤**——这是给 cron 用的全局清扫,`ScopedRepository` 的
        用户作用域在这里没有意义:worker 被杀时不会只杀某一个用户的任务。
        用的是 `created_at` 而不是"最后心跳",因为训练任务根本没有心跳;
        这个方法能判断的只是"它 RUNNING 得不合常理地久",不是"它确实死了"
        ——所以阈值必须远大于任何一次正常训练耗时。
        """
        result = await self.session.execute(
            select(MLModelRun).where(
                MLModelRun.status == MLModelStatus.RUNNING,
                MLModelRun.created_at < older_than,
            )
        )
        return result.scalars().all()

    async def force_fail(self, model_id: int, *, error: str, finished_at: datetime) -> None:
        """不带用户作用域的失败标记,只给上面那个清扫路径用。"""
        await self.session.execute(
            update(MLModelRun)
            .where(MLModelRun.id == model_id)
            .values(status=MLModelStatus.FAILED, error=error, finished_at=finished_at)
        )

    async def mark_running(self, model_id: int) -> None:
        await self._set_status(model_id, status=MLModelStatus.RUNNING, progress_pct=0)

    async def mark_completed(
        self, model_id: int, *, artifact_path: str, finished_at: datetime
    ) -> None:
        await self._set_status(
            model_id,
            status=MLModelStatus.COMPLETED,
            artifact_path=artifact_path,
            finished_at=finished_at,
            progress_pct=100,
        )

    async def mark_failed(self, model_id: int, *, error: str, finished_at: datetime) -> None:
        """失败任务记录完整错误信息;调用方仍需自行 commit——失败一个训练
        任务不该连带回滚同一事务里其它任务已经写好的东西。"""
        await self._set_status(
            model_id, status=MLModelStatus.FAILED, error=error, finished_at=finished_at
        )

    async def _set_status(self, model_id: int, **values: Any) -> None:
        await self.session.execute(
            update(MLModelRun)
            .where(MLModelRun.id == model_id, MLModelRun.user_id == self.user_id)
            .values(**values)
        )

    # ------------------------------------------------------------------
    # ml_model_results —— 无 user_id,归属经 ml_models 间接判定
    # ------------------------------------------------------------------

    async def get_result(self, model_id: int) -> MLModelResultRow | None:
        """**先确认这个模型属于当前用户**,再查结果——不能只按 `model_id`
        直查 `ml_model_results`,否则会绕开作用域读到别人的训练结果。
        """
        run = await self.get_by_id(model_id)
        if run is None:
            return None
        result = await self.session.execute(
            select(MLModelResultRow).where(MLModelResultRow.model_id == model_id)
        )
        return result.scalar_one_or_none()

    async def save_result(
        self,
        model_id: int,
        *,
        val_metrics_json: dict[str, Any],
        feature_importance_json: dict[str, Any],
        ic_series_json: dict[str, Any],
        fold_metrics_json: list[Any] | None = None,
    ) -> None:
        insert_stmt = pg_insert(MLModelResultRow).values(
            model_id=model_id,
            val_metrics_json=val_metrics_json,
            feature_importance_json=feature_importance_json,
            ic_series_json=ic_series_json,
            fold_metrics_json=fold_metrics_json,
        )
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=["model_id"],
            set_={
                "val_metrics_json": insert_stmt.excluded.val_metrics_json,
                "feature_importance_json": insert_stmt.excluded.feature_importance_json,
                "ic_series_json": insert_stmt.excluded.ic_series_json,
                "fold_metrics_json": insert_stmt.excluded.fold_metrics_json,
            },
        )
        await self.session.execute(upsert_stmt)


class MLModelSweepRepository(ScopedRepository[MLModelSweep]):
    """超参网格搜索。子 run 的读写仍然走 `MLModelRunRepository`——搜索只是
    给一批训练加了个共同的父记录,不是另一套模型存储。"""

    model = MLModelSweep

    async def create_sweep(
        self, *, name: str, algorithm: MLAlgorithm, grid: dict[str, Any]
    ) -> MLModelSweep:
        sweep = MLModelSweep(
            user_id=self.user_id, name=name, algorithm=algorithm, grid=grid
        )
        self.session.add(sweep)
        await self.session.flush()
        return sweep

    async def list_sweeps(self, *, limit: int = DEFAULT_LIST_LIMIT) -> Sequence[MLModelSweep]:
        result = await self.session.execute(
            select(MLModelSweep)
            .where(MLModelSweep.user_id == self.user_id)
            .order_by(MLModelSweep.created_at.desc())
            .limit(limit)
        )
        return result.scalars().all()

    async def list_points(self, sweep_id: int) -> Sequence[MLModelRun]:
        """一次搜索的全部网格点,按 id 升序——即入队顺序,也就是
        `expand_grid` 的确定性展开顺序,前端不必自己再排一遍。

        调用方须先确认 `sweep_id` 属于当前用户(`get_by_id`);这里也带上
        `user_id` 过滤作为第二道保险。
        """
        result = await self.session.execute(
            select(MLModelRun)
            .where(MLModelRun.sweep_id == sweep_id, MLModelRun.user_id == self.user_id)
            .order_by(MLModelRun.id)
        )
        return result.scalars().all()
