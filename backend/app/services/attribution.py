"""实盘/模拟盘账户的盈亏归因(纯函数)。

**回测能回答"靠什么赚钱",真金白银的账户不能** —— 这是这个模块要补的缺口。
`app/backtest/metrics.py::compute_report` 早就把回测的收益拆成价格盈亏 /
手续费 / 资金费三项,但对一个正在跑的账户,页面上只有"权益 98,432"这样一个
数字。账户一个月回撤 3%,查不出这 3% 是:

  (a) 长期净多头被资金费慢性放血,
  (b) 每小时调仓一次的手续费磨损,
  (c) 还是模型真的看错了方向。

三者的处理完全相反——分别是拉长持仓周期、调大 `min_weight_change` 少动手、
以及重训模型。没有归因,只能凭感觉挑一个改。

**符号约定与 `compute_report` 逐字一致**,这是本模块最要紧的约束:
`realized_pnl` 是毛价格盈亏,`fee` 正数表示成本,资金费 `amount` 正数表示
**收到**。对齐之后实盘归因与回测归因可以直接并排比较——否则两边各有一套
定义,"实盘比回测差"永远说不清是策略退化还是口径不同。
"""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class SymbolAttribution:
    """单个合约的盈亏分解。"""

    symbol: str
    price_pnl: Decimal
    """毛价格盈亏(已实现),不含手续费与资金费。"""

    fees: Decimal
    """手续费合计,**正数表示成本**。maker 返佣会让它变成负数。"""

    funding: Decimal
    """资金费净收,**正数表示收到**。净多头在正费率下这一项通常为负。"""

    fill_count: int

    @property
    def net(self) -> Decimal:
        """这个合约对账户的净贡献。"""
        return self.price_pnl - self.fees + self.funding


@dataclass(frozen=True)
class AccountAttribution:
    """账户级分解 + 逐合约明细。"""

    price_pnl: Decimal
    fees: Decimal
    funding: Decimal
    liquidation_loss: Decimal
    """强平造成的损失(正数 = 损失)。

    **它此前完全不在这个分解里,后果不是"少一项"而是给出错误答案。**
    实测一个被强平的模拟盘账户:`liquidation_events` 里记着损失 598.10,
    而归因返回 `net: -0.45`、`dominant_cost: "fees"` —— 差约 1300 倍,
    还把原因甩给了手续费。用户会照着它去调手续费假设,而真正发生的是
    仓位被强平清掉了。

    根因是 `PaperTradingEngine._check_liquidation` 不写 `Fill` 行,而这个
    分解完全建立在 fills 上。所以它的数据源是 `liquidation_events`,
    与另外三项互不重叠。

    符号约定与 `app/backtest/metrics.py::Attribution` 一致(那边
    `total = price_pnl - fees - funding_cost - liquidation_loss`),
    两边的报告才能并排比。
    """

    by_symbol: list[SymbolAttribution]

    @property
    def net(self) -> Decimal:
        return self.price_pnl - self.fees + self.funding - self.liquidation_loss

    @property
    def dominant_cost(self) -> str | None:
        """三项里拖累最大的那一项,给界面用一句话点出来。

        **只在它确实是"拖累"时才返回**:手续费恒为成本(除非全是 maker 返佣),
        但价格盈亏和资金费都可能是正的,那时它们不是成本。全部为正(账户
        纯赚)时返回 None——那时不存在"最大拖累"这个问题,硬挑一个只会
        制造焦虑。
        """
        drags = {
            "price_pnl": -self.price_pnl,
            "fees": self.fees,
            "funding": -self.funding,
            "liquidation": self.liquidation_loss,
        }
        worst = max(drags.items(), key=lambda kv: kv[1])
        return worst[0] if worst[1] > 0 else None


def build(
    rows: list[tuple[int, Decimal, Decimal, Decimal, int]],
    symbol_by_instrument_id: dict[int, str],
    liquidation_loss: Decimal = Decimal(0),
) -> AccountAttribution:
    """把仓储的聚合结果拼成归因。

    `rows` 是 `(instrument_id, price_pnl, fees, funding, fill_count)`,来自
    `TradingRepository.attribution_by_instrument`。

    **按净贡献降序排**:读的人最想知道的是"谁在赚、谁在亏",而不是合约
    的字母序。一个 30 个标的的池子里,真正值得动手的通常是两头那几个。

    查不到 symbol 的合约用 `instrument_id` 兜底显示,不丢行——合约被删掉了
    但它的历史成交还在,漏掉它会让分项之和对不上账户总数。
    """
    items = [
        SymbolAttribution(
            symbol=symbol_by_instrument_id.get(instrument_id, f"#{instrument_id}"),
            price_pnl=price_pnl,
            fees=fees,
            funding=funding,
            fill_count=fill_count,
        )
        for instrument_id, price_pnl, fees, funding, fill_count in rows
    ]
    items.sort(key=lambda item: item.net, reverse=True)
    return AccountAttribution(
        price_pnl=sum((i.price_pnl for i in items), Decimal(0)),
        fees=sum((i.fees for i in items), Decimal(0)),
        funding=sum((i.funding for i in items), Decimal(0)),
        liquidation_loss=liquidation_loss,
        by_symbol=items,
    )
