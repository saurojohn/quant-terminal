"""backtest_runs 加 progress_pct(Task 21)。

验收要求"状态 pending → running → completed/failed,含进度百分比"——四态
状态已经有了,进度是新的一列。默认 0,worker 在跑的过程中异步上报。

Revision ID: 0003
Revises: 0002
Create Date: 2026-08-07

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "backtest_runs",
        sa.Column("progress_pct", sa.SmallInteger(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("backtest_runs", "progress_pct")
