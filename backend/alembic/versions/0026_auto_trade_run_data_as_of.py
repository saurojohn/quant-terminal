"""auto_trade_runs 记录这一轮用的是哪个时刻的行情

**这一列是被一次查不下去的调查逼出来的。** 实测中出现过这样的现象:K 线表
冻结在 07:00 不再更新,`MAX_SCORE_BAR_AGE_INTERVALS` 这道陈旧检查把 10:45、
13:15、14:30 等大多数轮次都正确拦下了,却有 11:10、12:10、13:30 三轮通过并
走完了完整打分(四轮的 `scores` 逐字节相同,证明它们用的是同一份冻结数据)。
事后无法判定那几轮当时看到的 `as_of` 是什么——审计行里根本没记。

`model_id` 当初进这张表是同一个理由:"配置里的 model_id 随时可改,审计行得
自解释"。行情时刻比模型更该记——**它决定了这一轮的决策依据是不是真实的**,
而它不像 `model_id` 那样还能从配置里事后推断,过了就没了。

成功与跳过都要写:跳过时它恰恰是跳过的原因本身。可空是因为存量行补不出来,
以及少数在拿到任何行情之前就失败的轮次(标的池为空、模型加载失败)确实
没有这个值。

Revision ID: 0026
Revises: 0025
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "auto_trade_runs",
        sa.Column("data_as_of", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("auto_trade_runs", "data_as_of")
