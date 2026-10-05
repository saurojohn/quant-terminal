"""超参网格搜索:`ml_model_sweeps` 表 + `ml_models.sweep_id`。

与 `0013_backtest_sweeps` 同一形状,理由也一样:**搜索不引入新的训练执行
路径,也不新增结果存储**。每个网格点就是一行普通的 `ml_models`,由现有的
`train_model` 任务执行、写进现有的 `ml_model_results`。新表只回答"这批训练
属于同一次搜索、被扫的是哪几个超参"这个问题,进度与结论一律从子 run 现算。

`sweep_id` 可空:单独提交的训练不属于任何搜索,这是全部既有数据的形态。
`ON DELETE CASCADE` 是有意的——网格点脱离它所在的搜索没有解读价值。

Revision ID: 0020
Revises: 0019
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ml_model_sweeps",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("algorithm", sa.String(length=32), nullable=False),
        sa.Column("grid", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ml_model_sweeps_user_id", "ml_model_sweeps", ["user_id"])

    op.add_column("ml_models", sa.Column("sweep_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "fk_ml_models_sweep_id",
        "ml_models",
        "ml_model_sweeps",
        ["sweep_id"],
        ["id"],
        ondelete="CASCADE",
    )
    # 按搜索列出它的全部网格点(详情页主查询),以及删搜索时的级联——
    # Postgres 不会为外键自动建索引。
    op.create_index("ix_ml_models_sweep_id", "ml_models", ["sweep_id"])


def downgrade() -> None:
    op.drop_index("ix_ml_models_sweep_id", table_name="ml_models")
    op.drop_constraint("fk_ml_models_sweep_id", "ml_models", type_="foreignkey")
    op.drop_column("ml_models", "sweep_id")
    op.drop_index("ix_ml_model_sweeps_user_id", table_name="ml_model_sweeps")
    op.drop_table("ml_model_sweeps")
