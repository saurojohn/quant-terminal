"""auto_trade_runs 记录模型打分与模型 id

**没有打分,审计行只能告诉你"这一轮买了什么",答不出"为什么是它"。**
top-N 排名永远会挑满一个组合——哪怕模型对全池都毫无信心。三周后回头看一行
"做多 DOGE",分不清是模型确实看好它,还是它只是一堆烂分里最不烂的那个;而
这两种情况的处理完全相反(前者没什么可做的,后者说明该加一条最低分门槛)。

`model_id` 也一并记下来:`auto_trade_configs.model_id` 是可以随时改的,改完
之后所有历史审计行就再也说不清当初那批分是哪个模型打的。审计行必须自解释。

`model_id` **不建外键**:审计流水不该因为模型被删掉就跟着消失(CASCADE)、
也不该反过来把模型钉死删不掉(RESTRICT)。留一个裸整数,查不到就说明那个模型
已经不在了——这本身也是一条有用的信息。

两列都可空:标的池为空、模型加载失败、熔断触发这些跳过的轮次根本没走到打分
那一步,给它们编一个空字典会让"打了分但全是 0"和"压根没打分"混成一回事。

Revision ID: 0017
Revises: 0016
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "auto_trade_runs",
        sa.Column("scores", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column("auto_trade_runs", sa.Column("model_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("auto_trade_runs", "model_id")
    op.drop_column("auto_trade_runs", "scores")
