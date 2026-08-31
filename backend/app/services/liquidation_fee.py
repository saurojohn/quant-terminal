"""实盘账户的"强平预留手续费率"该取多少 —— 按交易所推导。

**为什么这不是"替用户猜手续费"。** `FeeConfigIn` 拒绝给费率默认值,理由是
手续费由账户等级决定、猜错了看起来跑通了结果却是错的。那条原则对**回测和
模拟盘**完全成立:那里的费率是一个建模选择,用户想假设什么就假设什么。

实盘不是。实盘账户已经绑定了一家具体的交易所,而强平价在实盘里不是一个
建模选择——**它是对"对方会在哪个价位把我平掉"的预测**。预测错了不叫口径
不同,叫算错了。Gate.io 官方文档(2025-08-19 UTC 版)的逐仓/全仓强平价
公式里明确带着 `Taker Fee Rate` 一项,官方算例也直接把它代进去求解;
Binance 官方 FAQ 的公式里没有这一项。这是**两家交易所的事实差异**,属于
"交易所差异是数据不是内核常数"(AD-2)那一类。

实测过这个缺口的大小:Gate.io BTC 多头 60415 / 10x,预留与不预留相差
**41.11 USDT**,而且方向是**低估风险**——价格跌到 Gate 的强平价时,不预留
的算法还认为距离强平有 41 个点。见
`tests/test_kernel_liquidation.py::TestGateOfficialWorkedExamples`。
"""

from decimal import Decimal

from app.domain.enums import AccountMode
from app.exchanges.gateio import EXCHANGE_NAME as GATEIO
from app.models.account import Account

RESERVES_TAKER_FEE: frozenset[str] = frozenset({GATEIO})
"""强平价里预留平仓手续费的交易所。

只列**查证过官方文档**的。没列进来的(binance/bybit/okx…)一律按不预留处理
——那是当前默认行为,把一家没查过的交易所加进来需要先找到它的官方公式,
而不是"看着像就归一类"。
"""


def effective_liquidation_fee_rate(row: Account) -> Decimal:
    """这个账户实际该用的强平预留费率。

    显式设过(非 0)就原样尊重——用户比这段代码更清楚自己的费率等级。

    **`0` 与"没设过"分不开,这里如实说明。** 列存的默认值就是 0,而至今
    没有任何账户设过它,所以对 LIVE 账户把 0 读作"没设过"是唯一说得通的
    解释。代价是:一个 Gate.io 实盘用户如果**真心想要**不预留的口径,填 0
    是达不到目的的——但那个口径对 Gate.io 本来就是错的(它不匹配交易所
    自己的行为),所以这个代价是可以接受的。
    """
    if row.liquidation_fee_rate != 0:
        return row.liquidation_fee_rate
    if row.mode is not AccountMode.LIVE:
        # 回测/模拟盘的费率是建模选择,不替用户决定。
        return row.liquidation_fee_rate
    if row.exchange not in RESERVES_TAKER_FEE:
        return row.liquidation_fee_rate
    # 负的 taker 费率(理论上不存在,maker 才有返佣)会把预留变成"倒贴",
    # 反而把强平价推远 —— 那是往低估风险的方向错,不能让它发生。
    return max(Decimal(0), row.taker_fee)
