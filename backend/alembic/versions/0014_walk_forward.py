"""Walk-forward 滚动训练(功能 #6)。

在此之前一个模型只在固定窗口上训练一次、在固定窗口上评估一次,拿到的
"样本外表现"是**一个窗口的一次观测**——分不出"模型有效"和"那段行情碰巧
适合它"。加这三列之后,验证区间可以切成多段各自独立地评估。

**默认值让既有行数据保持原样**:`walk_forward_folds` 默认 1,而单折在
`app/services/walk_forward.py` 里与切分前逐字等价,不是"近似等价"。
既有模型不重训、结果不变、语义不变。

Revision ID: 0014
Revises: 0013
Create Date: 2026-08-16

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCHEME_ENUM = sa.Enum("expanding", "rolling", name="walk_forward_scheme")


def upgrade() -> None:
    _SCHEME_ENUM.create(op.get_bind(), checkfirst=True)

    op.add_column(
        "ml_models",
        sa.Column("walk_forward_folds", sa.SmallInteger(), nullable=False, server_default="1"),
    )
    op.add_column(
        "ml_models",
        sa.Column(
            "walk_forward_scheme", _SCHEME_ENUM, nullable=False, server_default="expanding"
        ),
    )
    # 可空:既有结果行是切分之前算出来的,没有逐折数据可以回填,写一个
    # 编出来的"单折"进去等于伪造历史。
    op.add_column("ml_model_results", sa.Column("fold_metrics_json", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("ml_model_results", "fold_metrics_json")
    op.drop_column("ml_models", "walk_forward_scheme")
    op.drop_column("ml_models", "walk_forward_folds")
    _SCHEME_ENUM.drop(op.get_bind(), checkfirst=True)
