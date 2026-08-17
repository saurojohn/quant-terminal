"""实盘 Phase 1 — accounts.exchange 列 + exchange_credentials 表。

`AccountMode.LIVE` 本身不需要任何 DDL:`str_enum_column`(`app/models/base.py`)
用 `native_enum=False`,`accounts.mode` 只是一个没有 CHECK 约束的
`varchar(8)`(已用 `psql \\d accounts` 现场核实过),新增枚举成员是纯 Python
侧改动。

`exchange_credentials` 与 `auto_trade_configs`(0007)同一个"1:1 详情表"
模式——`account_id` 直接做主键,不单独建自增 id。

Revision ID: 0008
Revises: 0007
Create Date: 2026-08-11

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("exchange", sa.String(16), nullable=True))

    op.create_table(
        "exchange_credentials",
        sa.Column(
            "account_id",
            sa.BigInteger(),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("api_key_encrypted", sa.String(512), nullable=False),
        sa.Column("api_secret_encrypted", sa.String(512), nullable=False),
        sa.Column("is_testnet", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("exchange_credentials")
    op.drop_column("accounts", "exchange")
