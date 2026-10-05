"""对账差异台账

**在此之前,持仓对不上这件事只存在于日志里。** `_check_position_drift` 每
30 秒发现一次、告警一次;而一个真实的差异(你自己在交易所 App 上手工平了一
笔仓)永远不会自己消失——本地流水里那笔成交本来就不存在。同一条告警一天发
2880 次,告警于是变成背景噪音,真正新出现的差异反而淹没在里面。

而且没有任何地方能回答:现在到底有几条差异没解决?这条是什么时候开始的?
有没有人看过?

`acknowledged_delta` 是核销的关键:人核销的是**当时那个数额**,不是这个合约。
差额没变就继续闭嘴,一变就重新报——"我接受这个已知的 -1.5 ETH 缺口,但它要是
变了得告诉我"。少了这一列,一次核销就等于永久静音这个合约,那正是最危险的
形状。

**部分唯一索引**(`WHERE resolved_at IS NULL`)保证一个 (账户, 合约, 类型)
同时最多只有一条未核销的差异,同时允许历史上留下任意多条已核销的记录——
台账要留历史,那段缺口真实存在过,盈亏归因和税务记录都受它影响。

Revision ID: 0018
Revises: 0017
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

QTY = sa.Numeric(38, 12)


def upgrade() -> None:
    op.create_table(
        "reconciliation_breaks",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("local_qty", QTY, nullable=False),
        sa.Column("remote_qty", QTY, nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution", sa.String(16), nullable=True),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column("acknowledged_delta", QTY, nullable=True),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    # 一个 (账户, 合约, 类型) 同时最多一条未核销;已核销的可以有任意多条。
    op.create_index(
        "uq_reconciliation_breaks_open",
        "reconciliation_breaks",
        ["account_id", "instrument_id", "kind"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    # 台账页按账户查、按时间倒序列——覆盖这条路径。
    op.create_index(
        "ix_reconciliation_breaks_account_id_last_seen_at",
        "reconciliation_breaks",
        ["account_id", "last_seen_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_reconciliation_breaks_account_id_last_seen_at", table_name="reconciliation_breaks"
    )
    op.drop_index("uq_reconciliation_breaks_open", table_name="reconciliation_breaks")
    op.drop_table("reconciliation_breaks")
