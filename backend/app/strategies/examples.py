"""示例策略(Task 19)。

两个都刻意写得**很短**——这正是 `RotationStrategy` 存在的意义:轮动策略的
全部内容应该就是 `rank()` 里那几行打分逻辑,其余都是基类的事。

⚠️ **这些是接口示例,不是推荐的交易策略。** 它们没有经过任何样本外验证,
参数是随手定的。放在这里是为了证明基类可用、并给使用者一个可照抄的骨架。
"""

from collections.abc import Mapping
from decimal import Decimal

import numpy as np

from app.backtest.context import Context
from app.strategies.rotation import RotationStrategy
from app.strategies.weighting import Weighting


class MomentumRotation(RotationStrategy):
    """动量轮动:按过去 `lookback` 根的累计收益打分,做多最强的几个。

    最经典的横截面动量。加密永续上它长期有效性存疑(这个市场反转也很凶),
    但作为"基类能不能用"的验证足够了。
    """

    rebalance = "1d"
    top_n = 3
    weighting = Weighting.EQUAL
    leverage = Decimal(1)
    lookback = 60

    def rank(self, ctx: Context) -> Mapping[str, float]:
        scores: dict[str, float] = {}
        for symbol in ctx.universe:
            closes = ctx.history(symbol, "close", lookback=self.lookback)
            # **数据不足就不给分**,而不是给 0 分。给 0 分会让一个刚上市、
            # 什么都没发生的标的排在所有下跌标的之前 —— 那是纯粹的噪声,
            # 而且系统性地偏向新标的。
            if len(closes) < self.lookback or closes[0] <= 0:
                continue
            scores[symbol] = float(closes[-1] / closes[0] - 1.0)
        return scores


class VolatilityAdjustedMomentum(RotationStrategy):
    """波动率调整动量:用夏普式的"收益/波动"打分,权重按风险平价分配。

    与 `MomentumRotation` 的差别在于**同时用了两处风险信息**:打分时除以
    波动率(避免只挑波动最大的),分配权重时用协方差(避免押注在高度相关的
    一组标的上)。
    """

    rebalance = "1w"
    top_n = 3
    weighting = Weighting.RISK_PARITY
    leverage = Decimal(1)
    lookback = 60

    def rank(self, ctx: Context) -> Mapping[str, float]:
        from app.strategies.rotation import returns_from_closes

        scores: dict[str, float] = {}
        for symbol in ctx.universe:
            closes = ctx.history(symbol, "close", lookback=self.lookback)
            if len(closes) < self.lookback:
                continue
            returns = returns_from_closes(closes)
            volatility = float(np.std(returns))
            if volatility <= 0:
                continue  # 价格恒定:停牌或数据问题,不参与打分
            scores[symbol] = float(np.mean(returns)) / volatility
        return scores


class FundingCarry(RotationStrategy):
    """资金费率套利:**做多资金费率最负的合约——负费率时空头付钱给多头。**

    这是加密永续特有的一类现金流。Task 14 实测确认资金费常常是永续策略
    盈亏的主导项,所以它本身就值得作为信号使用。

    方向说明(容易搞反,所以写清楚):

    * 费率 > 0 → **多头付给空头**。想收这笔钱就得做空。
    * 费率 < 0 → **空头付给多头**。做多即可收钱。

    基类的规则是"取打分最高的 `top_n` 做多",所以这里打分取 `−费率`:
    费率越负、打分越高、越优先做多。想反过来收高费率合约的钱,就把
    `allow_short` 打开——基类会同时做空打分最低(即费率最高)的那几个。

    ⚠️ **它裸露着方向性风险。** 收到的资金费很可能被价格波动吞掉——极端
    费率往往正是价格单边行情的伴生现象。真正的资金费套利要用现货或反向
    合约对冲掉 delta,而本项目**不接现货**,所以这里只能给出裸腿版本。
    把这个局限写明,好过让使用者以为它是一个可以直接用的中性策略。

    打分用的是**已结算的**最近一次费率,不是预测值——`ctx` 根本拿不到未来
    数据(Task 17 的防线),策略作者不必自己小心。
    """

    # 与**最常见**的资金费结算周期对齐 —— 但 Task 14 实测 Gate.io 有 38%
    # 的合约是 4h、0.4% 是 1h,所以这个对齐对组合里的部分标的必然是错位的。
    # 组合持有多个结算周期不同的合约时,不存在一个能同时对齐所有标的的
    # 调仓周期;真要精确对齐得按标的分别调仓,那是另一个量级的复杂度。
    rebalance = "8h"
    top_n = 3
    weighting = Weighting.EQUAL
    leverage = Decimal(1)
    allow_short = False

    def __init__(self, funding_rates: Mapping[str, float] | None = None) -> None:
        super().__init__()
        # 回测里由调用方按时刻注入;真实接线在 Task 21 的回测任务层完成。
        self._rates: Mapping[str, float] = dict(funding_rates or {})

    def update_rates(self, rates: Mapping[str, float]) -> None:
        """由回测驱动方在每次资金费结算后更新。"""
        self._rates = dict(rates)

    def rank(self, ctx: Context) -> Mapping[str, float]:
        return {s: -rate for s, rate in self._rates.items() if s in ctx.universe}
