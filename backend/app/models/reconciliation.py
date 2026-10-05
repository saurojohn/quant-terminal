"""对账差异台账。

决策逻辑(什么时候开一条、什么时候只更新、什么时候重新报)全在
`app/services/reconciliation_ledger.py` 那个纯函数模块里,这里只是它的
存储形状。
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Numeric, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

QTY = Numeric(38, 12)


class ReconciliationBreak(Base):
    """一条对账差异,从被发现到被核销的完整一生。

    **不删记录。** 差异自行消失时标记 `resolution="disappeared"` 而不是删行:
    历史上那段缺口真实存在过,盈亏归因和税务记录都受它影响,抹掉它等于假装
    从来没发生。
    """

    __tablename__ = "reconciliation_breaks"
    __table_args__ = (
        # 一个 (账户, 合约, 类型) 同时最多只有一条未核销的差异;已核销的
        # 可以有任意多条历史记录。
        Index(
            "uq_reconciliation_breaks_open",
            "account_id",
            "instrument_id",
            "kind",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
        Index("ix_reconciliation_breaks_account_id_last_seen_at", "account_id", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    """差异类型。目前只有 `position_drift`——留一列而不是写死,是因为余额
    差异、成交笔数差异这些同类问题迟早也要进同一个台账,它们的生命周期
    (发现 → 重复观测 → 人工核销)完全一样。"""

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    """这条差异第一次被发现的时间。**这是台账最有用的一列**——"从什么时候
    开始对不上"直接圈定了要去交易所翻哪一段流水。"""

    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    local_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    remote_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)

    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """`acknowledged`(人核销)或 `disappeared`(差异自行消失)。两者必须
    分得清:前者是"人看过、认了",后者只是"这一轮对上了",完全不代表有人
    弄明白过发生了什么。"""

    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    acknowledged_delta: Mapped[Decimal | None] = mapped_column(QTY, nullable=True)
    """核销时的差额(`remote_qty - local_qty`)。

    **核销的是这个数额,不是这个合约。** 差额没变就继续闭嘴,一变就重新报。
    少了这一列,一次核销等于永久静音这个合约——在已知缺口之上又发生的新事
    再也没人会知道。
    """
