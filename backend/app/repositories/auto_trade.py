"""自动调仓配置与审计流水的仓储(Phase D)。

**不是 `ScopedRepository`**——`AutoTradeConfig`/`AutoTradeRun` 都没有
`user_id` 列,归属经 `account_id` 外键间接推导,和 `app.repositories.
trading.TradingRepository` 同一个设计。归属校验统一交给调用方
(`app/api/auto_trade.py` 复用 `app.api.paper.authorize_account`)在调用
这里任何方法之前做——这个仓储本身信任传进来的 `account_id` 已经通过校验。
"""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import AccountMode
from app.models.account import Account as AccountRow
from app.models.auto_trade import AutoTradeConfig, AutoTradeRun

DEFAULT_LIST_LIMIT = 50


class AutoTradeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------------
    # auto_trade_configs
    # ------------------------------------------------------------------

    async def get_config(self, account_id: int) -> AutoTradeConfig | None:
        return await self.session.get(AutoTradeConfig, account_id)

    async def upsert_config(
        self,
        account_id: int,
        *,
        model_id: int,
        universe_id: int,
        enabled: bool,
        top_n: int,
        allow_short: bool,
        leverage_cap: Decimal,
        interval: str,
        min_rebalance_interval_minutes: int,
        margin_buffer: Decimal,
        min_weight_change: Decimal,
        min_score: Decimal | None = None,
        maker_offset_bps: Decimal | None = None,
        max_notional_per_tick: Decimal | None = None,
        max_bar_participation: Decimal | None = None,
        max_drawdown_pct: Decimal | None = None,
        max_daily_loss_pct: Decimal | None = None,
    ) -> AutoTradeConfig:
        """建配置或改配置用同一个方法——1:1 关系下"新建"与"更新"是同一次
        `PUT` 语义,不需要调用方先查一次"有没有"再决定走哪条分支。

        **不在这里重置熔断状态**——开关配置和熔断状态是两件独立的事:
        改了 `top_n` 不该顺带把熔断解除,解除熔断必须是一次显式的操作
        (`reset_kill_switch`),不能是改别的字段时的副作用。
        """
        insert_stmt = pg_insert(AutoTradeConfig).values(
            account_id=account_id,
            model_id=model_id,
            universe_id=universe_id,
            enabled=enabled,
            top_n=top_n,
            allow_short=allow_short,
            leverage_cap=leverage_cap,
            interval=interval,
            min_rebalance_interval_minutes=min_rebalance_interval_minutes,
            margin_buffer=margin_buffer,
            min_weight_change=min_weight_change,
            min_score=min_score,
            maker_offset_bps=maker_offset_bps,
            max_notional_per_tick=max_notional_per_tick,
            max_bar_participation=max_bar_participation,
            max_drawdown_pct=max_drawdown_pct,
            max_daily_loss_pct=max_daily_loss_pct,
        )
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=["account_id"],
            set_={
                "model_id": insert_stmt.excluded.model_id,
                "universe_id": insert_stmt.excluded.universe_id,
                "enabled": insert_stmt.excluded.enabled,
                "top_n": insert_stmt.excluded.top_n,
                "allow_short": insert_stmt.excluded.allow_short,
                "leverage_cap": insert_stmt.excluded.leverage_cap,
                "interval": insert_stmt.excluded.interval,
                "min_rebalance_interval_minutes": insert_stmt.excluded.min_rebalance_interval_minutes,
                "margin_buffer": insert_stmt.excluded.margin_buffer,
                "min_weight_change": insert_stmt.excluded.min_weight_change,
                "min_score": insert_stmt.excluded.min_score,
                "maker_offset_bps": insert_stmt.excluded.maker_offset_bps,
                "max_notional_per_tick": insert_stmt.excluded.max_notional_per_tick,
                "max_bar_participation": insert_stmt.excluded.max_bar_participation,
                "max_drawdown_pct": insert_stmt.excluded.max_drawdown_pct,
                "max_daily_loss_pct": insert_stmt.excluded.max_daily_loss_pct,
            },
        ).returning(AutoTradeConfig)
        result = await self.session.execute(upsert_stmt)
        return result.scalar_one()

    async def delete_config(self, account_id: int) -> bool:
        config = await self.get_config(account_id)
        if config is None:
            return False
        await self.session.delete(config)
        return True

    async def list_enabled(self) -> Sequence[AutoTradeConfig]:
        """给 `app.worker.run_auto_trading` 用——只取真的该跑的账户:
        开着、且没被熔断。按 `account_id` 排序不是为了业务语义(哪个账户
        先调仓没有优先级之分),是让一次扫描内的处理顺序确定——不确定的
        扫描顺序会让"某个账户失败是否影响其它账户"这类回归测试变得不
        可靠(取决于 Postgres 恰好按什么顺序返回行)。

        **实盘账户(`AccountMode.LIVE`)不再被整体排除(实盘 Phase 4)**——
        `app/api/auto_trade.py::upsert_auto_trade_config` 现在允许实盘账户
        开自动调仓,前提是通过了那一层的安全阀校验(`max_notional_per_
        tick` 非空、凭据测试过连接)。这里保留一条防御性的第二道防线:
        三个安全阀任一为 NULL 的实盘账户依然被排除——万一将来某个新调用点
        绕过 API 层校验直接建了配置,不能把"这个账户配了安全阀"这件事的
        正确性完全押注在"建配置的地方肯定会先校验"这一个假设上。模拟盘
        账户不受这条限制(这几个字段本来就允许为空)。
        """
        result = await self.session.execute(
            select(AutoTradeConfig)
            .join(AccountRow, AutoTradeConfig.account_id == AccountRow.id)
            .where(
                AutoTradeConfig.enabled.is_(True),
                AutoTradeConfig.kill_switch_tripped.is_(False),
                (AccountRow.mode != AccountMode.LIVE)
                | (
                    AutoTradeConfig.max_notional_per_tick.is_not(None)
                    & AutoTradeConfig.max_drawdown_pct.is_not(None)
                    & AutoTradeConfig.max_daily_loss_pct.is_not(None)
                ),
            )
            .order_by(AutoTradeConfig.account_id)
        )
        return result.scalars().all()

    async def list_live_missing_safety_valves(self) -> Sequence[AutoTradeConfig]:
        """启用了、但因为安全阀没配齐而被 `list_enabled` 排除掉的实盘配置。

        **这个方法存在的唯一理由是"不要静默"。** `list_enabled` 对实盘账户
        要求三个安全阀全部非空——一个在这条要求上线之前就配好、只填了
        `max_notional_per_tick` 的实盘账户,升级之后会直接从调仓队列里消失。
        停下来是对的(缺风控阈值就不该拿真钱跑),但**无声地停下来不对**:
        用户会以为自动调仓还在跑,而它已经几天没动过了。

        调用方(`app/worker.py::_run_auto_trading`)每轮据此打一条警告。
        """
        result = await self.session.execute(
            select(AutoTradeConfig)
            .join(AccountRow, AutoTradeConfig.account_id == AccountRow.id)
            .where(
                AutoTradeConfig.enabled.is_(True),
                AutoTradeConfig.kill_switch_tripped.is_(False),
                AccountRow.mode == AccountMode.LIVE,
                AutoTradeConfig.max_notional_per_tick.is_(None)
                | AutoTradeConfig.max_drawdown_pct.is_(None)
                | AutoTradeConfig.max_daily_loss_pct.is_(None),
            )
            .order_by(AutoTradeConfig.account_id)
        )
        return result.scalars().all()

    async def update_last_run_at(self, account_id: int, ts: datetime) -> None:
        config = await self.get_config(account_id)
        if config is not None:
            config.last_run_at = ts

    async def trip_kill_switch(self, account_id: int, *, reason: str) -> None:
        config = await self.get_config(account_id)
        if config is not None:
            config.kill_switch_tripped = True
            config.kill_switch_reason = reason

    async def reset_kill_switch(self, account_id: int) -> None:
        config = await self.get_config(account_id)
        if config is not None:
            config.kill_switch_tripped = False
            config.kill_switch_reason = None

    # ------------------------------------------------------------------
    # auto_trade_runs —— 审计流水,只增不改
    # ------------------------------------------------------------------

    async def record_run(
        self,
        account_id: int,
        *,
        ts: datetime,
        target_weights: dict[str, Any],
        achieved_weights: dict[str, Any],
        skipped: list[Any],
        scaled_down: Decimal | None,
        order_count: int,
        error: str | None,
        scores: dict[str, float] | None = None,
        model_id: int | None = None,
        data_as_of: datetime | None = None,
    ) -> AutoTradeRun:
        # `scores`/`model_id` 默认 None:标的池为空、模型加载失败、熔断触发
        # 这些轮次根本没走到打分那一步,写一个空字典会让"打了分但都是 0"
        # 和"压根没打分"混成一回事。
        run = AutoTradeRun(
            account_id=account_id,
            ts=ts,
            target_weights=target_weights,
            achieved_weights=achieved_weights,
            skipped=skipped,
            scaled_down=scaled_down,
            order_count=order_count,
            error=error,
            scores=scores,
            model_id=model_id,
            data_as_of=data_as_of,
        )
        self.session.add(run)
        await self.session.flush()
        return run

    async def get_run(self, account_id: int, run_id: int) -> AutoTradeRun | None:
        """按 `(account_id, run_id)` 取,不是只按 `run_id`——少了账户这一半,
        任何知道 id 的用户都能读到别人账户的调仓记录。"""
        result = await self.session.execute(
            select(AutoTradeRun).where(
                AutoTradeRun.id == run_id, AutoTradeRun.account_id == account_id
            )
        )
        return result.scalar_one_or_none()

    async def list_runs(self, account_id: int, *, limit: int = DEFAULT_LIST_LIMIT) -> Sequence[AutoTradeRun]:
        result = await self.session.execute(
            select(AutoTradeRun)
            .where(AutoTradeRun.account_id == account_id)
            .order_by(AutoTradeRun.ts.desc())
            .limit(limit)
        )
        return result.scalars().all()
