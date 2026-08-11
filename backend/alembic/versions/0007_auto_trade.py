"""auto_trade_configs / auto_trade_runs — 模拟盘实时自动调仓的配置与审计流水。

`auto_trade_configs` 与 `accounts` 1:1(`account_id` 主键,没有独立自增
id),没有 `user_id`——归属经 `account_id` 外键间接推导,与 `ml_model_results`
(0006)同一个设计。`auto_trade_runs` 是每次 tick 一行的审计流水,不是
hypertable——tick 频率是分钟级、账户数量有限,量级和 `backtest_runs` 同一
数量级,不需要 TimescaleDB 那套。

Revision ID: 0007
Revises: 0006
Create Date: 2026-08-11

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RATE = sa.Numeric(14, 10)
LEVERAGE = sa.Numeric(8, 4)


def upgrade() -> None:
    op.create_table(
        "auto_trade_configs",
        sa.Column(
            "account_id",
            sa.BigInteger(),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "model_id", sa.BigInteger(), sa.ForeignKey("ml_models.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "universe_id",
            sa.BigInteger(),
            sa.ForeignKey("universes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("top_n", sa.SmallInteger(), nullable=False, server_default="3"),
        sa.Column("allow_short", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("leverage_cap", LEVERAGE, nullable=False, server_default="1"),
        sa.Column("interval", sa.String(8), nullable=False, server_default="1h"),
        sa.Column("min_rebalance_interval_minutes", sa.SmallInteger(), nullable=False, server_default="60"),
        sa.Column("margin_buffer", RATE, nullable=False, server_default="0.10"),
        sa.Column("min_weight_change", RATE, nullable=False, server_default="0.005"),
        sa.Column("kill_switch_tripped", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("kill_switch_reason", sa.Text(), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("extra_params", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
    )

    op.create_table(
        "auto_trade_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "account_id", sa.BigInteger(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("target_weights", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("achieved_weights", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("skipped", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("scaled_down", RATE, nullable=True),
        sa.Column("order_count", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_auto_trade_runs_account_id_ts", "auto_trade_runs", ["account_id", "ts"])


def downgrade() -> None:
    op.drop_index("ix_auto_trade_runs_account_id_ts", table_name="auto_trade_runs")
    op.drop_table("auto_trade_runs")
    op.drop_table("auto_trade_configs")
