"""auto_trade_configs 增加挂单调仓的偏移基点

**调仓此前永远下市价单。** `plan_rebalance` 只产出 `market_order(...)`,而
账户的费率是 maker **-0.0001(返佣)** vs taker **+0.00075**——每调一次仓,
成交的每一份名义价值都比它需要的多付 0.00085。而手续费恰恰是盈亏归因里最
常见的那个"最大拖累"。

可空、默认关闭:这是一个会改变真实下单行为的开关(挂单可能不成交),不该
因为升级了一个版本就自动生效。

Revision ID: 0022
Revises: 0021
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Numeric(10,4):基点数,几十到几百是常见范围;留四位小数是为了能表达
    # 「半个基点」这类很近的挂法。
    op.add_column(
        "auto_trade_configs", sa.Column("maker_offset_bps", sa.Numeric(10, 4), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("auto_trade_configs", "maker_offset_bps")
