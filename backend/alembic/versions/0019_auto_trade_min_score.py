"""auto_trade_configs 增加最低分门槛

**top-N 排名永远会挑满一个组合,哪怕模型对全池所有标的都是负预测。** 实测过
一次真实的 tick:全池两个标的分别是 -0.0011308 和 -0.0012330,模型认为两个
都要跌,而策略照样 100% 做多了其中"没那么差"的那个。没有门槛,策略在没有机会
的行情里也会一直满仓换手,白交手续费——而手续费恰恰是盈亏归因里最常见的那个
"最大拖累"。

**可空,默认关闭。** 这是一个会改变既有账户交易行为的开关,不该因为升级了一个
版本就自动生效;而且门槛该定在多少完全取决于模型的打分尺度(实测在 1e-3 量级),
猜一个默认值只会猜错。

Revision ID: 0019
Revises: 0018
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Numeric(20,12):打分实测在 1e-3 量级,门槛要能表达到更细的位数;
    # 用浮点列会让"我填的 0.001 存进去变成 0.0009999999"这种问题冒出来。
    op.add_column(
        "auto_trade_configs", sa.Column("min_score", sa.Numeric(20, 12), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("auto_trade_configs", "min_score")
