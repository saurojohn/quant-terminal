"""参数扫描(功能 #5):`backtest_sweeps` 表 + `backtest_runs.sweep_id`。

**扫描不引入新的回测执行路径,也不新增结果存储**:每个网格点就是一行
普通的 `backtest_runs`,由现有的 `run_backtest` 任务执行、写进现有的
`backtest_results`。新表只回答"这批 run 属于同一次实验、被扫的是哪几个
参数"这个问题,进度与结论一律从子 run 现算,不做任何冗余状态。

`sweep_id` 可空:单独提交的回测不属于任何扫描,这是绝大多数既有数据的
形态,不能强制回填一个假的父记录。`ON DELETE CASCADE` 是有意的——网格点
脱离它所在的扫描没有解读价值。

Revision ID: 0013
Revises: 0012
Create Date: 2026-08-16

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "backtest_sweeps",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("strategy_key", sa.String(length=64), nullable=False),
        sa.Column("grid", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_backtest_sweeps_user_id", "backtest_sweeps", ["user_id"])

    op.add_column("backtest_runs", sa.Column("sweep_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "fk_backtest_runs_sweep_id",
        "backtest_runs",
        "backtest_sweeps",
        ["sweep_id"],
        ["id"],
        ondelete="CASCADE",
    )
    # 两个用途:按扫描列出它的全部网格点(详情页的主查询),以及删扫描时的
    # 级联——Postgres 不会为外键自动建索引。
    op.create_index("ix_backtest_runs_sweep_id", "backtest_runs", ["sweep_id"])


def downgrade() -> None:
    op.drop_index("ix_backtest_runs_sweep_id", table_name="backtest_runs")
    op.drop_constraint("fk_backtest_runs_sweep_id", "backtest_runs", type_="foreignkey")
    op.drop_column("backtest_runs", "sweep_id")
    op.drop_index("ix_backtest_sweeps_user_id", table_name="backtest_sweeps")
    op.drop_table("backtest_sweeps")
