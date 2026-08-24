"""accounts 增加「挂单要穿过才成交」开关

与 `BacktestConfig.fill_requires_trade_through` 同一件事的模拟盘一侧。关着
(默认)是"触及即成交",等于假设你排在该价位队列的最前面且没有竞争者。

**这个开关和 `spread_bps` 是互补的两半:** 价差只作用在吃单上,挂单成交仍按
挂单价——所以光有价差,maker 双边往返在返佣账户上依然是净收入。挂单那部分
的真实成本来自队列位置与逆向选择,正是这个开关要逼近的东西。

可空布尔、默认 false:开着会改变既有模拟盘账户的成交结果。

Revision ID: 0025
Revises: 0024
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column(
            "fill_requires_trade_through",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("accounts", "fill_requires_trade_through")
