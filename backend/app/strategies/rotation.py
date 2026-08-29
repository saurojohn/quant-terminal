"""轮动策略基类(Task 19,DESIGN.md §5.3)。

策略作者**只写 `rank()`**——横截面打分。选 top_n、算权重、生成调仓订单、
处理合约粒度与保证金约束,全部由基类完成。

这个分工是本项目的核心用例决定的:轮动策略的 alpha 在打分逻辑里,而
"把权重变成订单"是一堆与 alpha 无关、却极容易出错的脏活(DESIGN.md §5.3
直言这是业余实现最常翻车的地方)。把脏活收进基类,策略作者就没机会写错。
"""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal

import numpy as np
import numpy.typing as npt

from app.backtest.context import Context
from app.backtest.rebalancer import RebalancePlan
from app.strategies.schedule import RebalanceSchedule, SchedulePredicate
from app.strategies.weighting import (
    Weighting,
    covariance_from_returns,
    equal_weights,
    inverse_vol_weights,
    normalise,
    risk_parity_weights,
    score_proportional_weights,
)


def returns_from_closes(closes: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """收盘价序列 → 简单收益率序列。

    用简单收益率而非对数收益率:后续要按权重线性加总成组合收益,而对数
    收益**不可跨资产线性相加**——组合的对数收益不等于成分对数收益的加权和。
    在组合语境下混用会引入一个随波动率增大的系统性偏差。
    """
    if len(closes) < 2:
        return np.empty(0, dtype=np.float64)
    previous = closes[:-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        result = np.where(previous != 0, (closes[1:] - previous) / previous, 0.0)
    return np.asarray(result, dtype=np.float64)


class RotationStrategy:
    """轮动策略基类。子类只需实现 `rank()`。

    子类可覆盖的声明式参数:

    * `rebalance` —— 调仓周期(`"1d"` / `"1w"` / `"4h"` …,或一个谓词)
    * `top_n` —— 做多的标的数
    * `weighting` —— 四种权重方案之一
    * `leverage` —— 目标组合杠杆(AD-5:可在 `rank()` 里动态改)
    * `allow_short` —— 是否同时做空打分最低的 `top_n` 个
    * `lookback` —— 计算波动率/协方差需要的历史根数
    """

    rebalance: str | SchedulePredicate = "1d"
    top_n: int = 3
    weighting: Weighting = Weighting.EQUAL
    leverage: Decimal = Decimal(1)

    maker_offset_bps: Decimal | None = None
    """挂单调仓的偏移基点。`None`(默认)= 市价单,与这个字段加入之前一样。

    给了数值就改下 post-only 限价单,挂在标记价 ± 该基点数处——省下的是
    taker 与 maker 的费差,代价是**可能不成交**(见 `plan_rebalance`)。

    **要让挂单真的有机会成交,回测还得把 `BacktestConfig.limit_resting_bars`
    设成大于 0**:默认 0 表示下一根开盘价上不成交就撤掉,那样挂单调仓在回测
    里会表现成"从来没交易过"。两个开关分处策略与引擎两层,是因为"挂多远"
    是策略的决定,"挂多久"是执行环境的性质。"""
    allow_short: bool = False
    lookback: int = 60

    def __init__(self) -> None:
        self._schedule = RebalanceSchedule(self.rebalance)
        self.plans: list[tuple[datetime, RebalancePlan]] = []
        """每次调仓的时刻与完整计划。**保留下来供报告使用**——哪些目标没
        达成、被缩减了多少,是判断"策略表现是不是被执行约束扭曲了"的唯一
        依据;带上时刻是因为"按时间查看每次调仓"(Task 21/22 的报告需求)
        没有别的地方能拿到——`RebalancePlan` 本身不携带时间戳。"""

    # ------------------------------------------------------------------
    # 子类实现
    # ------------------------------------------------------------------

    def rank(self, ctx: Context) -> Mapping[str, float]:
        """横截面打分。返回 `symbol -> score`,分越高越看好。

        **只需要给分,不需要关心怎么变成仓位。** 返回的标的可以少于标的池
        (数据不足的可以直接不给分),基类会在可交易集合里取 top_n。
        """
        raise NotImplementedError("轮动策略必须实现 rank()")

    # ------------------------------------------------------------------
    # Strategy 协议
    # ------------------------------------------------------------------

    def on_start(self, ctx: Context) -> None:
        return None

    def on_fill(self, ctx: Context, fill: object) -> None:
        return None

    def on_funding(self, ctx: Context, payment: object) -> None:
        return None

    def on_liquidation(self, ctx: Context, event: object) -> None:
        return None

    def on_bar(self, ctx: Context) -> None:
        if not self._schedule.should_rebalance(ctx.now):
            return

        scores = {s: v for s, v in self.rank(ctx).items() if s in ctx.tradable}
        targets = self._targets(ctx, scores) if scores else {}

        # **没有任何标的够格 = 空仓,不是"保持原样"。**
        #
        # 这两种情况此前都是直接 `return`,于是上一轮的持仓被一直扛着。
        # 整个"择时进出"类策略——趋势过滤、regime 切换、打分门槛——在这个
        # 基类下全部退化成"只进不出",而且**退化得没有任何提示**:调仓计划
        # 列表里只是少了几条记录,报告不会说"策略想空仓但没空成"。
        #
        # 实测:一个前 3 根给分、之后一律不给分的策略,价格从 100 跌到 20,
        # 权益 20080 而不是 ~100000 —— 白扛了 80% 的下跌。
        #
        # 而且这让回测与实盘分叉:`app/services/auto_trading.py` 的
        # `min_score` 门槛明确实现了"没通过门槛的名额留成现金",也就是说
        # **实盘能部分空仓,而这个行为在回测里跑不出来**——用户没法回测他
        # 实盘正在用的那个开关。
        #
        # `plan_rebalance` 的语义本来就是"完整的目标状态描述,没写进去的
        # 持仓会被平掉",所以传空字典正好表达空仓,不需要新机制。
        self.plans.append(
            (
                ctx.now,
                ctx.set_target_weights(
                    targets, leverage=self.leverage, maker_offset_bps=self.maker_offset_bps
                ),
            )
        )

    # ------------------------------------------------------------------

    def _targets(self, ctx: Context, scores: Mapping[str, float]) -> dict[str, Decimal]:
        """打分 → 目标权重。多空两条腿分别算权重,再各占一半总敞口。"""
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        longs = ranked[: self.top_n]
        shorts = ranked[-self.top_n :] if self.allow_short else []
        # 标的不够分成两腿时,优先保住多头腿 —— 空头是可选增强,
        # 而"多空同时持有同一个标的"是自相矛盾的仓位。
        shorts = [s for s in shorts if s not in longs]

        if not longs:
            return {}

        long_weights = self._weights_for(ctx, longs, scores)
        if not shorts:
            return normalise(long_weights, Decimal(1))

        short_weights = self._weights_for(ctx, shorts, {s: -scores[s] for s in shorts})
        targets = {
            **normalise(long_weights, Decimal("0.5")),
            **{s: -w for s, w in normalise(short_weights, Decimal("0.5")).items()},
        }
        return targets

    def _weights_for(
        self, ctx: Context, symbols: list[str], scores: Mapping[str, float]
    ) -> dict[str, Decimal]:
        if self.weighting is Weighting.EQUAL:
            return equal_weights(symbols)

        if self.weighting is Weighting.SCORE_PROPORTIONAL:
            return score_proportional_weights({s: scores[s] for s in symbols})

        returns = {
            s: returns_from_closes(ctx.history(s, "close", lookback=self.lookback))
            for s in symbols
        }

        if self.weighting is Weighting.INVERSE_VOL:
            vols = {
                s: float(np.std(r)) if len(r) >= 2 else 0.0 for s, r in returns.items()
            }
            return inverse_vol_weights(vols)

        covariance = covariance_from_returns(returns, symbols)
        if covariance is None:
            # 样本量不足以估协方差 —— **退化为等权而不是硬算**。
            # 在噪声上做精细优化,得到的是噪声。
            return equal_weights(symbols)
        return risk_parity_weights(covariance, symbols)
