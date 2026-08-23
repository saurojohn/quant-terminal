"""`orders.source`:这张单是谁下的。

**挂单调仓需要"撤掉上一轮自己挂的单"这个能力,而此前无从分辨。**
`client_order_id` 是一个裸的 uuid4,手工下的单和自动调仓下的单长得一模一样。
市价调仓时这不是问题(市价单立即成交,没有残留);改成挂单之后,上一轮没
成交的单会一直挂在盘口,下一轮必须先撤掉它再重新挂——否则两轮的单会同时
在场,成交起来就是双倍仓位。

而"撤掉这个账户所有未完结的单"是不能接受的:用户自己在界面上挂的限价单会
被一起撤掉,那是在毁掉用户的意图。所以要有一个明确的来源标记。

默认 `manual`:既有数据里手工下单占绝大多数,而把一批来源不明的历史订单
标成 `auto_trade` 会让"撤掉自己挂的单"这个动作波及到它们。**不确定时选
不会造成撤单的那一边。**

Revision ID: 0021
Revises: 0020
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column("source", sa.String(16), nullable=False, server_default="manual"),
    )


def downgrade() -> None:
    op.drop_column("orders", "source")
