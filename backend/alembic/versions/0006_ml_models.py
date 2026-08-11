"""ml_models / ml_model_results — ML 收益预测因子的训练生命周期表。

与 `backtest_runs`/`backtest_results` 同一个两表拆分:`ml_models` 是带
`user_id` 的生命周期行,`ml_model_results` 是无 `user_id` 的 1:1 详情行
(归属靠 `model_id` 外键推导)。不是 hypertable——这是"每次训练一行"的
生命周期记录,不是高频时序数据,follow `backtest_runs` 的 `op.create_table`
写法,不走 `0001` 里给 klines 等表用的 TimescaleDB 路径。

Revision ID: 0006
Revises: 0005
Create Date: 2026-08-11

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op
from app.models.base import str_enum_column
from app.models.ml import MLAlgorithm, MLModelStatus

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ml_models",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("algorithm", str_enum_column(MLAlgorithm, "ml_algorithm"), nullable=False),
        sa.Column(
            "feature_factor_names", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("target_horizon", sa.SmallInteger(), nullable=False),
        sa.Column(
            "universe_id",
            sa.BigInteger(),
            sa.ForeignKey("universes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("interval", sa.String(8), nullable=False),
        sa.Column("train_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("train_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("val_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("val_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sample_interval_hours", sa.SmallInteger(), nullable=False, server_default="24"),
        sa.Column("hyperparams", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "status",
            str_enum_column(MLModelStatus, "ml_model_status"),
            nullable=False,
            server_default=MLModelStatus.PENDING.value,
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("progress_pct", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("artifact_path", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "ml_model_results",
        sa.Column(
            "model_id",
            sa.BigInteger(),
            sa.ForeignKey("ml_models.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "val_metrics_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("feature_importance_json", JSONB(), nullable=True),
        sa.Column("ic_series_json", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("ml_model_results")
    op.drop_table("ml_models")
