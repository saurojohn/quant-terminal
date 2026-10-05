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


class TrendFilteredMomentum(RotationStrategy):
    """动量轮动,但**只在标的自己的高周期趋势向上时才给分**。

    这是最常见的一条多周期规则:小周期挑入场,大周期定方向。此前在这个
    项目里写不出来——`ctx.history` 只能按回测的基础周期取数,没有第二个入口。

    **过滤的是每个标的自己的高周期趋势,不是大盘。** 拿 BTC 当总闸的写法在
    加密里很常见,但它会让整个标的池的仓位在同一时刻齐进齐出,把一个横截面
    策略悄悄变成一个择时策略——那时再看回测,分不清收益来自选股还是来自
    那一个择时判断。
    """

    rebalance = "1d"
    top_n = 3
    weighting = Weighting.EQUAL
    leverage = Decimal(1)
    lookback = 60

    trend_period = "1d"
    """趋势过滤所用的高周期。应当比回测的基础周期大,否则这个过滤没有意义
    ——同周期下它退化成"收盘价高于自己的均线",那是另一回事。"""

    trend_lookback = 20
    """高周期上取几根算均线。20 根日线约等于一个月。"""

    def rank(self, ctx: Context) -> Mapping[str, float]:
        scores: dict[str, float] = {}
        for symbol in ctx.universe:
            closes = ctx.history(symbol, "close", lookback=self.lookback)
            if len(closes) < self.lookback or closes[0] <= 0:
                continue

            daily = ctx.history.resampled(
                symbol, self.trend_period, "close", lookback=self.trend_lookback
            )
            # **高周期预热不够就不给分**,和基础周期那条同一个理由:此时
            # "趋势"这个词还没有内容,给分等于让过滤器在最初一段时间形同虚设,
            # 而回测的开头恰恰会被后面几百根 bar 的表现盖过去,没人会发现。
            if len(daily) < self.trend_lookback:
                continue
            if daily[-1] <= float(np.nanmean(daily)):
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
        """由回测驱动方在每次资金费结算后更新。

        **合并,不是替换。** 每个 `FundingEvent` 只携带**在那一瞬间结算**的
        那几个合约(`build_timeline` 是按时间戳分组的),而不同合约的结算周期
        不同(实测 Gate.io 有 8h/4h/1h 三种,起点也各不相同),所以任何一个
        时刻通常只有两三个合约在结算。

        整个替换掉的话,策略在每个时刻只"知道"那两三个合约的费率,
        `rank()` 也就只给它们打分 —— 后果是**整个策略的实际持仓宽度被锁死在
        两三个,`top_n` 形同虚设**:实测标的池 16 个、top_n 分别设成 1/3/5,
        每次调仓的非零持仓数中位数**都是 2**;`allow_short` 在 top_n≥3 时更是
        几乎不可能生效(空头腿取的是 `ranked[-top_n:]`,需要打分的标的数多于
        `top_n` 才有得可空,实测 top_n=5 时空头权重是 **0** 个)。

        引擎那边的注释写的是"**全字段率**,不是只有持仓中的那几个"——意图
        一直是让它看到整个标的池,只是传过来的 `event.rates` 本身就只有那一
        瞬间结算的几个。这里把"最近一次已知费率"保留下来,意图才真正兑现。

        保留旧值是 point-in-time 安全的:留下的都是**过去**已经结算过的费率,
        不是预测。已下架的标的会在 `rank()` 里被 `ctx.universe` 过滤掉。
        """
        self._rates = {**self._rates, **rates}

    def rank(self, ctx: Context) -> Mapping[str, float]:
        return {s: -rate for s, rate in self._rates.items() if s in ctx.universe}


class MeanReversion(RotationStrategy):
    """短期均值回归:做多**跌得最狠**的,赌反弹。

    与 `MomentumRotation` 方向完全相反,这不是重复而是刻意的对照组。加密
    永续市场在不同时间尺度上两种效应并存:日线以上偏动量,小时级别的急跌
    往往伴随过度反应和随后的反弹。两个策略共存的意义在于**同一套回测/
    实盘设施可以直接量化"到底哪种在当前市场生效"**,而不是靠感觉选边。

    `lookback` 默认取得比动量短得多(24 根 vs 60 根)——均值回归吃的是
    短期过度反应,窗口一长就变成了在做反向动量,那是另一回事。
    """

    rebalance = "4h"
    top_n = 3
    weighting = Weighting.EQUAL
    leverage = Decimal(1)
    lookback = 24

    def rank(self, ctx: Context) -> Mapping[str, float]:
        scores: dict[str, float] = {}
        for symbol in ctx.universe:
            closes = ctx.history(symbol, "close", lookback=self.lookback)
            if len(closes) < self.lookback or closes[0] <= 0:
                continue
            # 取负号:跌得越多分越高,排序逻辑与其它策略保持一致
            # (`RotationStrategy` 统一按"分高的做多")。
            scores[symbol] = -float(closes[-1] / closes[0] - 1.0)
        return scores


class LowVolatility(RotationStrategy):
    """低波动:做多波动率最低的几个。

    股票市场上著名的"低波动异象"——低波动组合长期风险调整后收益反而更好。
    这个策略把它搬到加密永续上做检验。

    **它同时是一个有用的对照基准**:任何一个复杂策略如果跑不赢"无脑做多
    最不波动的三个币",那它多出来的复杂度就没有产生价值。这类朴素基准
    在策略研究里的作用不亚于策略本身。
    """

    rebalance = "1d"
    top_n = 3
    weighting = Weighting.INVERSE_VOL
    leverage = Decimal(1)
    lookback = 30

    def rank(self, ctx: Context) -> Mapping[str, float]:
        scores: dict[str, float] = {}
        for symbol in ctx.universe:
            closes = ctx.history(symbol, "close", lookback=self.lookback)
            if len(closes) < self.lookback:
                continue
            returns = [
                float(closes[i] / closes[i - 1] - 1.0)
                for i in range(1, len(closes))
                if closes[i - 1] > 0
            ]
            if len(returns) < 2:
                continue
            mean = sum(returns) / len(returns)
            variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
            if variance <= 0:
                # 价格完全没动过——通常是停牌/流动性枯竭,不是"低风险"。
                # 跳过而不是给一个无穷大的分数。
                continue
            scores[symbol] = -(variance**0.5)  # 取负:波动越低分越高
        return scores


class BreakoutMomentum(RotationStrategy):
    """突破动量:做多**离区间高点最近**的标的。

    与 `MomentumRotation` 的区别是形状而非幅度。累计收益率只看首尾两点,
    一个先涨 50% 又跌回原地的标的和一个一路横盘的标的得分相同;这个策略
    看的是"现在离最近的高点还有多远",天然排除了那些冲高回落的标的,
    留下的是仍在趋势中的。

    打分用回撤的负值(离高点越近分越高),与 `Drawdown` 因子同一个量纲。
    """

    rebalance = "1d"
    top_n = 3
    weighting = Weighting.EQUAL
    leverage = Decimal(1)
    lookback = 20

    def rank(self, ctx: Context) -> Mapping[str, float]:
        scores: dict[str, float] = {}
        for symbol in ctx.universe:
            closes = ctx.history(symbol, "close", lookback=self.lookback)
            if len(closes) < self.lookback:
                continue
            peak = max(closes)
            if peak <= 0:
                continue
            scores[symbol] = float(closes[-1] / peak - 1.0)  # 回撤,负值,越接近 0 越好
        return scores
