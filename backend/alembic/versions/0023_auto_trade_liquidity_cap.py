"""auto_trade_configs 增加按标的的流动性上限

**此前唯一的规模约束是 `max_notional_per_tick`,而它只看一次 tick 的名义
总额,不看任何单个标的撑不撑得住。** 上限设 5 万、top_n=3 等权,每个标的
约 1.67 万美元;而库里 AKE 的 1h `quote_volume` 中位数是 8000 美元——这一单
是那个市场整整一小时全部成交额的 208%,而杠杆上限、保证金缓冲、名义上限、
回撤熔断会全部通过。

可空、默认关闭:它会改变真实的下单行为(某些标的的加仓会被拦下),不该
因为升级了一个版本就自动生效。

Revision ID: 0023
Revises: 0022
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Numeric(10,6):比例而不是百分数(0.1 = 10%)。六位小数是为了能表达
    # 万分之几——流动性很好的标的上,把上限设得很小是合理的。
    op.add_column(
        "auto_trade_configs", sa.Column("max_bar_participation", sa.Numeric(10, 6), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("auto_trade_configs", "max_bar_participation")
