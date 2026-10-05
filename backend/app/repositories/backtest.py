"""回测任务与结果的仓储(Task 21)。

`BacktestRun` 有 `user_id`,走 `ScopedRepository`;`BacktestResult` 没有
(它的主键就是 `run_id`,归属通过外键间接经 `BacktestRun` 判定)——所以
结果表的读写方法直接写在这个仓储里,而不是单独给它一个
`ScopedRepository` 子类(`app/repositories/base.py` 的 `__init_subclass__`
本来就会拒绝这种误用)。
"""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models.strategy import BacktestResult as BacktestResultRow
from app.models.strategy import BacktestRun, BacktestStatus, BacktestSweep
from app.repositories.base import ScopedRepository

DEFAULT_LIST_LIMIT = 50


class BacktestRunRepository(ScopedRepository[BacktestRun]):
    model = BacktestRun

    async def create_run(
        self,
        *,
        strategy_id: int,
        universe_id: int,
        params: dict[str, Any],
        start: datetime,
        end: datetime,
        initial_capital: Decimal,
        fee_config: dict[str, Any],
        slippage_config: dict[str, Any],
        sweep_id: int | None = None,
    ) -> BacktestRun:
        run = BacktestRun(
            user_id=self.user_id,
            strategy_id=strategy_id,
            universe_id=universe_id,
            sweep_id=sweep_id,
            params=params,
            start=start,
            end=end,
            initial_capital=initial_capital,
            fee_config=fee_config,
            slippage_config=slippage_config,
            status=BacktestStatus.PENDING,
        )
        self.session.add(run)
        await self.session.flush()
        return run

    async def list_runs(self, *, limit: int = DEFAULT_LIST_LIMIT) -> Sequence[BacktestRun]:
        """按提交时间倒序——最近提交的排在最前面,符合"看任务列表"的直觉。

        **参数扫描的网格点(`sweep_id` 非空)不出现在这个列表里**:一次扫描
        能生成几十行只差一格参数的 run,混进历史列表会把真正单独提交的回测
        全部挤走。它们在扫描详情页里按网格排布展示,那才是能读懂它们的地方。
        """
        result = await self.session.execute(
            select(BacktestRun)
            .where(BacktestRun.user_id == self.user_id, BacktestRun.sweep_id.is_(None))
            .order_by(BacktestRun.created_at.desc())
            .limit(limit)
        )
        return result.scalars().all()

    async def list_stale_running(self, older_than: datetime) -> Sequence[BacktestRun]:
        """`RUNNING` 且已经跑了太久的回测任务——与
        `MLModelRunRepository.list_stale_running` 同一个理由与同样的局限。"""
        result = await self.session.execute(
            select(BacktestRun).where(
                BacktestRun.status == BacktestStatus.RUNNING,
                BacktestRun.created_at < older_than,
            )
        )
        return result.scalars().all()

    async def force_fail(self, run_id: int, *, error: str, finished_at: datetime) -> None:
        """不带用户作用域的失败标记,只给上面那个清扫路径用。"""
        await self.session.execute(
            update(BacktestRun)
            .where(BacktestRun.id == run_id)
            .values(status=BacktestStatus.FAILED, error=error, finished_at=finished_at)
        )

    async def mark_running(self, run_id: int) -> None:
        await self._set_status(run_id, status=BacktestStatus.RUNNING, progress_pct=0)

    async def mark_completed(self, run_id: int, *, finished_at: datetime) -> None:
        await self._set_status(
            run_id, status=BacktestStatus.COMPLETED, finished_at=finished_at, progress_pct=100
        )

    async def set_progress(self, run_id: int, pct: int) -> None:
        """独立于状态转换的轻量更新——跑一次回测期间会调用很多次,
        不走 `_set_status` 是因为那三个终态转换各自只发生一次,语义不同。
        """
        await self.session.execute(
            update(BacktestRun)
            .where(BacktestRun.id == run_id, BacktestRun.user_id == self.user_id)
            .values(progress_pct=max(0, min(100, pct)))
        )

    async def mark_failed(self, run_id: int, *, error: str, finished_at: datetime) -> None:
        """失败任务记录完整错误信息;调用方仍需自行 commit ——失败一条任务
        不该连带回滚同一事务里其它任务已经写好的东西。"""
        await self._set_status(
            run_id, status=BacktestStatus.FAILED, error=error, finished_at=finished_at
        )

    async def _set_status(self, run_id: int, **values: Any) -> None:
        await self.session.execute(
            update(BacktestRun)
            .where(BacktestRun.id == run_id, BacktestRun.user_id == self.user_id)
            .values(**values)
        )

    # ------------------------------------------------------------------
    # backtest_results —— 无 user_id,归属经 backtest_runs 间接判定
    # ------------------------------------------------------------------

    async def get_result(self, run_id: int) -> BacktestResultRow | None:
        """**先确认这个 run 属于当前用户**,再查结果——不能只按 `run_id`
        直查 `backtest_results`,否则会绕开作用域读到别人的回测结果。
        """
        run = await self.get_by_id(run_id)
        if run is None:
            return None
        result = await self.session.execute(
            select(BacktestResultRow).where(BacktestResultRow.run_id == run_id)
        )
        return result.scalar_one_or_none()

    async def save_result(
        self,
        run_id: int,
        *,
        metrics_json: dict[str, Any],
        equity_curve: dict[str, Any],
        fills_json: list[Any],
        rebalances_json: list[Any],
        degradation_notes: dict[str, Any],
    ) -> None:
        insert_stmt = pg_insert(BacktestResultRow).values(
            run_id=run_id,
            metrics_json=metrics_json,
            equity_curve=equity_curve,
            fills_json=fills_json,
            rebalances_json=rebalances_json,
            degradation_notes=degradation_notes,
        )
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=["run_id"],
            set_={
                "metrics_json": insert_stmt.excluded.metrics_json,
                "equity_curve": insert_stmt.excluded.equity_curve,
                "fills_json": insert_stmt.excluded.fills_json,
                "rebalances_json": insert_stmt.excluded.rebalances_json,
                "degradation_notes": insert_stmt.excluded.degradation_notes,
            },
        )
        await self.session.execute(upsert_stmt)


class BacktestSweepRepository(ScopedRepository[BacktestSweep]):
    """参数扫描(功能 #5)。子 run 的读写仍然走 `BacktestRunRepository`——
    扫描只是给一批 run 加了个共同的父记录,不是另一套回测存储。"""

    model = BacktestSweep

    async def create_sweep(
        self, *, name: str, strategy_key: str, grid: dict[str, Any]
    ) -> BacktestSweep:
        sweep = BacktestSweep(
            user_id=self.user_id, name=name, strategy_key=strategy_key, grid=grid
        )
        self.session.add(sweep)
        await self.session.flush()
        return sweep

    async def list_sweeps(self, *, limit: int = DEFAULT_LIST_LIMIT) -> Sequence[BacktestSweep]:
        result = await self.session.execute(
            select(BacktestSweep)
            .where(BacktestSweep.user_id == self.user_id)
            .order_by(BacktestSweep.created_at.desc())
            .limit(limit)
        )
        return result.scalars().all()

    async def list_points(self, sweep_id: int) -> Sequence[BacktestRun]:
        """一次扫描的全部网格点,按 id 升序——即入队顺序,也就是
        `expand_grid` 的确定性展开顺序,前端不必自己再排一遍。

        调用方须先确认 `sweep_id` 属于当前用户(`get_by_id`);这里也带上
        `user_id` 过滤作为第二道保险。
        """
        result = await self.session.execute(
            select(BacktestRun)
            .where(BacktestRun.sweep_id == sweep_id, BacktestRun.user_id == self.user_id)
            .order_by(BacktestRun.id)
        )
        return result.scalars().all()

    async def metrics_by_run_id(self, run_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        """一次查询取回全部网格点的指标。

        **刻意只取 `metrics_json` 这一列**:`backtest_results` 还存着逐笔
        成交和权益曲线,几十个点全量取回来是几十兆的 JSON,而扫描结果表
        一个格子只显示几个数字。
        """
        if not run_ids:
            return {}
        result = await self.session.execute(
            select(BacktestResultRow.run_id, BacktestResultRow.metrics_json).where(
                BacktestResultRow.run_id.in_(run_ids)
            )
        )
        return {row.run_id: row.metrics_json for row in result}
