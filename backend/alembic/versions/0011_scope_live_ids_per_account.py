"""实盘 Phase 2/3 补丁 — exchange_order_id/exchange_fill_id 唯一约束按账户
限定范围,不再是全库唯一。

`0009_live_orders.py` 把这两列做成了**全局**唯一约束——这在当时看起来是
"交易所的订单/成交 id 本来就唯一"的合理假设,但交易所只保证 id 在**它自己
的订单簿**里唯一,不同交易所(Gate.io/Binance)甚至同一交易所下的不同账户,
id 空间完全独立、可能重叫。一旦两个不同的实盘账户(不同用户,或同一用户
两个账户)恰好从各自交易所拿到同一个字符串形式的订单/成交 id,原来的全局
唯一约束会让第二笔插入直接报唯一键冲突,而这个冲突与"这笔成交是否已经
处理过"毫无关系——是一个完全不该发生的误报。

`fills` 表本身不存 `account_id`(只挂在 `order_id` 下,原有的 `list_fills`/
`latest_fill_ts` 都是经 `orders` 表一跳查询),要把唯一约束限定到账户范围
必须先把 `account_id` 冗余存一份到 `fills` 表——Postgres 的唯一/排他约束
只能建在同一张表的列上,没有"跨表唯一"这回事。回填用一次性 `UPDATE ...
FROM orders` 从既有数据推出来,不是留给应用层自己保证一致性。

Revision ID: 0011
Revises: 0010
Create Date: 2026-08-12

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_orders_exchange_order_id", "orders", type_="unique")
    op.create_unique_constraint(
        "uq_orders_account_exchange_order_id", "orders", ["account_id", "exchange_order_id"]
    )

    op.add_column("fills", sa.Column("account_id", sa.BigInteger(), nullable=True))
    op.execute(
        "UPDATE fills SET account_id = orders.account_id "
        "FROM orders WHERE orders.id = fills.order_id"
    )
    op.alter_column("fills", "account_id", nullable=False)
    op.create_foreign_key(
        "fk_fills_account_id", "fills", "accounts", ["account_id"], ["id"], ondelete="CASCADE"
    )

    op.drop_constraint("uq_fills_exchange_fill_id", "fills", type_="unique")
    op.create_unique_constraint(
        "uq_fills_account_exchange_fill_id", "fills", ["account_id", "exchange_fill_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_fills_account_exchange_fill_id", "fills", type_="unique")
    op.create_unique_constraint("uq_fills_exchange_fill_id", "fills", ["exchange_fill_id"])

    op.drop_constraint("fk_fills_account_id", "fills", type_="foreignkey")
    op.drop_column("fills", "account_id")

    op.drop_constraint("uq_orders_account_exchange_order_id", "orders", type_="unique")
    op.create_unique_constraint("uq_orders_exchange_order_id", "orders", ["exchange_order_id"])
