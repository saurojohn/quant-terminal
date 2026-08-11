"""accounts 加手续费/强平费率配置(Task 23)。

模拟盘下单要经内核算保证金与手续费,需要 `InstrumentSpec.from_instrument`
的 `maker_fee`/`taker_fee`/`liquidation_fee_rate`——Task 21 已经确立了
"手续费不猜默认值"这条规矩(`app/schemas/backtest.py::FeeConfigIn`),这里
延续同一立场:`maker_fee`/`taker_fee` 不给默认值,建账户时必须显式给出;
`liquidation_fee_rate` 默认 0,与内核 `InstrumentSpec` 自身的默认值一致
(取值本身还等 Checkpoint 3 用户核对 Gate.io 官方计算器后再定,见
`tasks/todo.md`)。

Revision ID: 0004
Revises: 0003
Create Date: 2026-08-07

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RATE = sa.Numeric(14, 10)


def upgrade() -> None:
    op.add_column("accounts", sa.Column("maker_fee", RATE, nullable=False))
    op.add_column("accounts", sa.Column("taker_fee", RATE, nullable=False))
    op.add_column(
        "accounts",
        sa.Column("liquidation_fee_rate", RATE, nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("accounts", "liquidation_fee_rate")
    op.drop_column("accounts", "taker_fee")
    op.drop_column("accounts", "maker_fee")
