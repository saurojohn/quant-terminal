"""accounts 增加模拟盘价差(spread_bps)

**模拟盘此前完全不计价差。** `PaperTradingEngine` 两处调用
`match_order_at_price` 都没有传 `slippage`,成交按实时价原样撮合——实测同一
瞬间市价买与市价卖的成交价都是 100000,价差成本为 0。叠加账户费率里 maker
是**返佣**(-0.0001),一次 10 万名义的 POST_ONLY 双边挂单往返**净赚 20 USDT**:
什么都不做也能赚钱。

而挂单调仓(`auto_trade_configs.maker_offset_bps`)正跑在这条路径上,于是
模拟盘的表现会系统性地优于回测和实盘——恰恰是本项目最在意的那种分叉。

可空、默认关闭:开着它会改变既有模拟盘账户的成交价,进而让它们的历史权益
曲线不再自洽。要不要开、开多少,是每个账户自己的选择。

Revision ID: 0024
Revises: 0023
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Numeric(10,4):基点数。四位小数是为了能表达"半个基点"这类很窄的价差
    # ——BTC 这种深度极好的合约,真实半价差就在零点几个基点的量级。
    op.add_column("accounts", sa.Column("spread_bps", sa.Numeric(10, 4), nullable=True))


def downgrade() -> None:
    op.drop_column("accounts", "spread_bps")
