"""universes 加 is_adhoc 标记(Task 30a 实测发现)。

`UniverseRepository.get_or_create_adhoc`(Task 21)会给回测 API 直接传入的
合约列表合成一个真实的 `Universe` 行,纯粹是为了满足 `backtest_runs.
universe_id` 的外键约束和 AD-8 的快照语义,不是用户在 Task 26/30a 里创建
的标的池。之前没有字段区分这两类,导致 Task 30a 浏览器验证时,标的池管理
界面的列表里出现了本 session 早些时候回测/选股联调时自动生成的
`ad-hoc:53,54` 这类内部记录——这是数据卫生问题,不是把它们从界面里隐藏
成"看不见但还在"就够了,需要在模型层面标记清楚。

回填规则:按 `get_or_create_adhoc` 自己的命名约定(`f"ad-hoc:{ids}"`)识别
已经在库里的历史记录,标记为 `is_adhoc=true`;新增列默认 `false`,不影响
其它现有标的池。

Revision ID: 0005
Revises: 0004
Create Date: 2026-08-10

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "universes",
        sa.Column("is_adhoc", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.execute("UPDATE universes SET is_adhoc = true WHERE name LIKE 'ad-hoc:%'")


def downgrade() -> None:
    op.drop_column("universes", "is_adhoc")
