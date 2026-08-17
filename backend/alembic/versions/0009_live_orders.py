"""实盘 Phase 2 — orders.exchange_order_id / fills.exchange_fill_id + 幂等状态机新枚举值。

`OrderStatus` 新增 `submitting`/`submission_unknown` 两个值,最长的
`submission_unknown` 是 19 个字符,超过了 `orders.status` 现有的
`varchar(16)`(此前最长值 `partially_filled` 恰好 16 字符)——`str_enum_
column`(`app/models/base.py`)按 Python 枚举的最长值自动定长,新增枚举值
后必须同步 `ALTER COLUMN` 加宽,否则新状态会在写入时被静默截断/报错。

`exchange_order_id`/`exchange_fill_id` 都是可空 + 唯一约束:模拟盘/回测
订单与成交恒为 NULL(NULL 在 Postgres 唯一约束里互不冲突,多行 NULL 不会
撞唯一键),只有实盘订单/成交才会填这两列。

Revision ID: 0009
Revises: 0008
Create Date: 2026-08-11

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# "submission_unknown" 是新枚举集合里最长的值。
NEW_STATUS_COLUMN_WIDTH = 19


def upgrade() -> None:
    op.alter_column("orders", "status", type_=sa.String(NEW_STATUS_COLUMN_WIDTH))

    op.add_column("orders", sa.Column("exchange_order_id", sa.String(64), nullable=True))
    op.create_unique_constraint(
        "uq_orders_exchange_order_id", "orders", ["exchange_order_id"]
    )

    op.add_column("fills", sa.Column("exchange_fill_id", sa.String(64), nullable=True))
    op.create_unique_constraint(
        "uq_fills_exchange_fill_id", "fills", ["exchange_fill_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_fills_exchange_fill_id", "fills", type_="unique")
    op.drop_column("fills", "exchange_fill_id")

    op.drop_constraint("uq_orders_exchange_order_id", "orders", type_="unique")
    op.drop_column("orders", "exchange_order_id")

    # 缩窄回原宽度前必须确认没有行用到了新状态——降级路径不做这个校验,
    # 与本项目其它迁移的 downgrade 一致假设"降级只在没有相关数据时执行"。
    op.alter_column("orders", "status", type_=sa.String(16))
