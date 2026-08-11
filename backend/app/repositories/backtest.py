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
from app.models.strategy import BacktestRun, BacktestStatus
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
    ) -> BacktestRun:
        run = BacktestRun(
            user_id=self.user_id,
            strategy_id=strategy_id,
            universe_id=universe_id,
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
        """按提交时间倒序——最近提交的排在最前面,符合"看任务列表"的直觉。"""
        result = await self.session.execute(
            select(BacktestRun)
            .where(BacktestRun.user_id == self.user_id)
            .order_by(BacktestRun.created_at.desc())
            .limit(limit)
        )
        return result.scalars().all()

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
