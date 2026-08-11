"""初始 schema:全部业务表 + TimescaleDB hypertable + 压缩策略。

对应 DESIGN.md §6。表创建顺序遵循外键依赖:先维度表(users/instruments),
再时序表(klines 等,建成 hypertable),再依赖 users/instruments 的业务表。

Revision ID: 0001
Revises:
Create Date: 2026-08-06

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from alembic import op
from app.domain.enums import (
    AccountMode,
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
)
from app.models.base import str_enum_column
from app.models.strategy import BacktestStatus

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PRICE = sa.Numeric(24, 8)
CONTRACT_SIZE = sa.Numeric(24, 12)
QTY = sa.Numeric(32, 12)
MONEY = sa.Numeric(32, 8)
RATE = sa.Numeric(14, 10)
VOLUME = sa.Numeric(32, 8)

# 每张 hypertable 的 (表名, 分区列, compress_segmentby, 压缩阈值)。
# 分区列必须已经是该表主键的一部分——Timescale 的硬性要求,
# 四张表的复合主键在建表时都以时间列收尾,正是为此。
HYPERTABLES: list[tuple[str, str, str, str]] = [
    ("klines", "open_time", "instrument_id, interval", "30 days"),
    ("mark_price_klines", "open_time", "instrument_id, interval", "30 days"),
    ("funding_rates", "funding_time", "instrument_id", "30 days"),
    ("open_interest", "ts", "instrument_id", "30 days"),
]


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE")

    op.create_table(
        "users",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("email", sa.String(255), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "instruments",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("exchange", sa.String(32), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("raw_symbol", sa.String(64), nullable=False),
        sa.Column("contract_type", str_enum_column(ContractType, "contract_type"), nullable=False),
        sa.Column("base", sa.String(16), nullable=False),
        sa.Column("quote", sa.String(16), nullable=False),
        sa.Column("settle", sa.String(16), nullable=False),
        sa.Column("tick_size", PRICE, nullable=False),
        sa.Column("qty_step", CONTRACT_SIZE, nullable=False),
        sa.Column("min_qty", CONTRACT_SIZE, nullable=False),
        sa.Column("min_notional", PRICE, nullable=False),
        sa.Column("contract_size", CONTRACT_SIZE, nullable=False),
        sa.Column("max_leverage", sa.Integer(), nullable=False),
        sa.Column("margin_model", str_enum_column(MarginModel, "margin_model"), nullable=False),
        sa.Column("funding_interval_hours", sa.Integer(), nullable=False),
        sa.Column("status", str_enum_column(InstrumentStatus, "instrument_status"), nullable=False),
        sa.Column("listed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delisted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("exchange", "symbol", name="uq_instruments_exchange_symbol"),
    )

    op.create_table(
        "margin_tiers",
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("tier", sa.Integer(), primary_key=True),
        sa.Column("notional_floor", PRICE, nullable=False),
        sa.Column("notional_cap", PRICE, nullable=False),
        sa.Column("maintenance_margin_rate", sa.Numeric(10, 8), nullable=False),
        sa.Column("maintenance_amount", PRICE, nullable=False),
        sa.Column("max_leverage", sa.Integer(), nullable=False),
    )

    op.create_table(
        "klines",
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("interval", sa.String(8), primary_key=True),
        sa.Column("open_time", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("open", PRICE, nullable=False),
        sa.Column("high", PRICE, nullable=False),
        sa.Column("low", PRICE, nullable=False),
        sa.Column("close", PRICE, nullable=False),
        sa.Column("volume", VOLUME, nullable=False),
        sa.Column("quote_volume", VOLUME, nullable=False),
        sa.Column("trades", sa.Integer(), nullable=False),
    )

    op.create_table(
        "mark_price_klines",
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("interval", sa.String(8), primary_key=True),
        sa.Column("open_time", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("open", PRICE, nullable=False),
        sa.Column("high", PRICE, nullable=False),
        sa.Column("low", PRICE, nullable=False),
        sa.Column("close", PRICE, nullable=False),
    )

    op.create_table(
        "funding_rates",
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("funding_time", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("rate", RATE, nullable=False),
        sa.Column("mark_price", PRICE, nullable=False),
    )

    op.create_table(
        "open_interest",
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ts", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("oi", VOLUME, nullable=False),
        sa.Column("oi_value", VOLUME, nullable=False),
    )

    for table_name, time_column, segmentby, compress_after in HYPERTABLES:
        op.execute(
            f"SELECT create_hypertable('{table_name}', by_range('{time_column}'), "
            "migrate_data => true)"
        )
        op.execute(
            f"ALTER TABLE {table_name} SET ("
            "timescaledb.compress, "
            f"timescaledb.compress_segmentby = '{segmentby}'"
            ")"
        )
        op.execute(f"SELECT add_compression_policy('{table_name}', INTERVAL '{compress_after}')")

    op.create_table(
        "universes",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "universe_snapshots",
        sa.Column(
            "universe_id",
            sa.BigInteger(),
            sa.ForeignKey("universes.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("effective_from", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("instrument_ids", ARRAY(sa.BigInteger()), nullable=False),
    )

    op.create_table(
        "factor_values",
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("factor_name", sa.String(64), primary_key=True),
        sa.Column("ts", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("rank_pct", sa.Float(), nullable=True),
    )

    op.create_table(
        "accounts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("mode", str_enum_column(AccountMode, "account_mode"), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("settle_currency", sa.String(16), nullable=False),
        sa.Column("wallet_balance", MONEY, nullable=False),
        sa.Column("margin_mode", str_enum_column(MarginMode, "margin_mode"), nullable=False),
        sa.Column("position_mode", str_enum_column(PositionMode, "position_mode"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "positions",
        sa.Column(
            "account_id",
            sa.BigInteger(),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("side", str_enum_column(PositionSide, "position_side"), nullable=False),
        sa.Column("qty", QTY, nullable=False),
        sa.Column("entry_price", PRICE, nullable=False),
        sa.Column("leverage", sa.Integer(), nullable=False),
        sa.Column("isolated_margin", MONEY, nullable=True),
        sa.Column("realized_pnl", MONEY, nullable=False),
        sa.Column("cum_funding", MONEY, nullable=False),
    )

    op.create_table(
        "orders",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "account_id", sa.BigInteger(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("side", str_enum_column(OrderSide, "order_side"), nullable=False),
        sa.Column("type", str_enum_column(OrderType, "order_type"), nullable=False),
        sa.Column("qty", QTY, nullable=False),
        sa.Column("price", PRICE, nullable=True),
        sa.Column("stop_price", PRICE, nullable=True),
        sa.Column("reduce_only", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("time_in_force", str_enum_column(TimeInForce, "time_in_force"), nullable=False),
        sa.Column("status", str_enum_column(OrderStatus, "order_status"), nullable=False),
        sa.Column("client_order_id", sa.String(64), nullable=False),
        sa.Column("created_at_bar", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "account_id", "client_order_id", name="uq_orders_account_client_order_id"
        ),
    )

    op.create_table(
        "fills",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "order_id", sa.BigInteger(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("price", PRICE, nullable=False),
        sa.Column("qty", QTY, nullable=False),
        sa.Column("fee", PRICE, nullable=False),
        sa.Column("fee_rate", RATE, nullable=False),
        sa.Column("is_maker", sa.Boolean(), nullable=False),
        sa.Column("realized_pnl", PRICE, nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "funding_payments",
        sa.Column(
            "account_id",
            sa.BigInteger(),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("funding_time", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("rate", RATE, nullable=False),
        sa.Column("position_qty", QTY, nullable=False),
        sa.Column("mark_price", PRICE, nullable=False),
        sa.Column("amount", PRICE, nullable=False),
    )

    op.create_table(
        "leverage_changes",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "account_id", sa.BigInteger(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("from_leverage", sa.Integer(), nullable=False),
        sa.Column("to_leverage", sa.Integer(), nullable=False),
    )

    op.create_table(
        "liquidation_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "account_id", sa.BigInteger(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("qty", QTY, nullable=False),
        sa.Column("price", PRICE, nullable=False),
        sa.Column("loss", PRICE, nullable=False),
    )

    op.create_table(
        "strategies",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("code_ref", sa.String(255), nullable=False),
        sa.Column("params_schema", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )

    op.create_table(
        "backtest_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "strategy_id",
            sa.BigInteger(),
            sa.ForeignKey("strategies.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "universe_id",
            sa.BigInteger(),
            sa.ForeignKey("universes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("params", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("initial_capital", MONEY, nullable=False),
        sa.Column("fee_config", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("slippage_config", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "status",
            str_enum_column(BacktestStatus, "backtest_status"),
            nullable=False,
            server_default=BacktestStatus.PENDING.value,
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "backtest_results",
        sa.Column(
            "run_id",
            sa.BigInteger(),
            sa.ForeignKey("backtest_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("metrics_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("equity_curve", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("trades_ref", sa.String(255), nullable=True),
        sa.Column("degradation_notes", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )


def downgrade() -> None:
    op.drop_table("backtest_results")
    op.drop_table("backtest_runs")
    op.drop_table("strategies")
    op.drop_table("liquidation_events")
    op.drop_table("leverage_changes")
    op.drop_table("funding_payments")
    op.drop_table("fills")
    op.drop_table("orders")
    op.drop_table("positions")
    op.drop_table("accounts")
    op.drop_table("factor_values")
    op.drop_table("universe_snapshots")
    op.drop_table("universes")
    op.drop_table("open_interest")
    op.drop_table("funding_rates")
    op.drop_table("mark_price_klines")
    op.drop_table("klines")
    op.drop_table("margin_tiers")
    op.drop_table("instruments")
    op.drop_table("users")
