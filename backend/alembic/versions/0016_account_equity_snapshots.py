"""账户权益时序 + 回撤/日亏熔断阈值。

**这个系统此前不记得自己昨天值多少钱。** `accounts.wallet_balance` 是原地
覆盖的当前值,`AccountSnapshot`(权益/可用保证金/保证金率)是每次请求现算
的 dataclass,`equity_curve` 只存在于 `backtest_results` —— 回测有净值曲线,
真金白银的账户没有。

这一件缺失同时卡死三件事:

  1. **回撤熔断**——不知道历史高点就无法定义回撤。现有四道安全阀
     (`leverage_cap`/`margin_buffer`/`max_notional_per_tick`/
     `min_rebalance_interval_minutes`)全是"单次 tick 的几何形状"约束,
     没有一条读取"我到底在赚还是在亏"。
  2. **实盘与回测的偏离**——没有实盘净值曲线可比。
  3. **"这轮亏损是什么时候开始的"**——只能从 fills 逐笔反推,还得把
     funding_payments 并进去才算得准。

所以先有这张表,后两件才有地基。

**不做 hypertable**,与 `auto_trade_runs`(0007)同一个判断:采样是分钟级、
账户数量有限,量级远达不到 `klines` 那个数量级,TimescaleDB 那套分区/压缩
在这里只是额外的运维面。

Revision ID: 0016
Revises: 0015
Create Date: 2026-08-17

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MONEY = sa.Numeric(32, 8)
RATE = sa.Numeric(14, 10)


def upgrade() -> None:
    op.create_table(
        "account_equity_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "account_id",
            sa.BigInteger(),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("equity", MONEY, nullable=False),
        sa.Column("wallet_balance", MONEY, nullable=False),
        # 可空:实盘账户的保证金率目前拿不到可靠来源(见 live_engine.py),
        # 存 NULL 表示"这一刻不知道",不是"这一刻是 0"。
        sa.Column("margin_ratio", RATE, nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        # 每个账户同一时刻只留一条——采样点由调用方对齐到整分钟,重复写入
        # (调仓 tick 与定时采样撞在一起)靠这个约束幂等吸收,不靠应用层判重。
        sa.UniqueConstraint("account_id", "ts", name="uq_account_equity_snapshots_account_ts"),
    )
    # **不另建索引。** 查询形状恒定是
    # `WHERE account_id = ? AND ts >= ? ORDER BY ts`,而上面那条唯一约束的
    # 底层就是 btree (account_id, ts) —— 再建一个同列同序的索引是完全重复的
    # 写放大,一行收益都没有。

    # --- 结果反馈型安全阀:两个阈值 ---
    #
    # 可空且无默认值,与 `max_notional_per_tick` 同一条既有规矩:直接决定
    # 亏损上限的数字不该有隐式默认。实盘账户开启自动调仓时由 API 层强制要求
    # 非空(见 app/api/auto_trade.py)。
    op.add_column(
        "auto_trade_configs", sa.Column("max_drawdown_pct", RATE, nullable=True)
    )
    op.add_column(
        "auto_trade_configs", sa.Column("max_daily_loss_pct", RATE, nullable=True)
    )


def downgrade() -> None:
    op.drop_column("auto_trade_configs", "max_daily_loss_pct")
    op.drop_column("auto_trade_configs", "max_drawdown_pct")
    op.drop_table("account_equity_snapshots")
