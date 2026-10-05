"""最低分门槛该定在多少:拿这个账户自己的历史打分回答(纯函数)。

**上一步给了开关,没给刻度。** `min_score` 现在能设了,但设多少?表单上只能
写一句"打分实测在 1e-3 量级"——那是我在一个账户上看到的数字,换个模型、换个
目标变量就完全不是那个尺度了。让人凭一句话去猜一个直接决定要不要下单的阈值,
等于把这个功能的成败押在猜得准不准上。

`auto_trade_runs.scores` 现在逐轮存着**全池**的原始打分。于是这个问题有一个
不需要猜的答法:**把候选门槛拿到历史上重放一遍,看它当初会拦掉什么。**

  门槛 0.0000 →  12 轮里 3 轮空仓,平均敞口 71%
  门槛 0.0012 →  12 轮里 7 轮空仓,平均敞口 38%

这是事实陈述,不是建议:它不告诉你该选哪个,只告诉你每个选择当初意味着什么。
选哪个取决于"我宁愿错过机会还是宁愿白交手续费",那是人的偏好,不是数据能
决定的事。

**重放必须走 `rank_targets` 本身,不能另写一份"差不多"的算法。** 预览与实盘
用同一个函数,才谈得上"当初会怎样";各写一份的话,两边一旦有一点差异,这张
表就是在骗人——而且是在一个人会照着它设风控参数的地方骗人。

**候选门槛从数据里长出来,不写死。** 写死 0.001/0.002 那种候选值只在我碰巧
见过的那个尺度上成立。这里取历史打分的分位数,尺度自动跟着模型走。
"""

from dataclasses import dataclass
from decimal import Decimal
from statistics import quantiles

from app.services.auto_trading import rank_targets

MIN_SCORED_ROUNDS = 5
"""少于这么多轮历史时什么都不给。

**一轮历史回答不了"这个门槛好不好"。** 实测过:账户只有 1 轮打分记录时,
五个候选分位数全都落在那一轮仅有的两个分数之间,于是五行结果一模一样——
一张看起来很像回事、实际什么都没测量的表。这正是整个项目反复要避开的那种
东西,因为人会照着它设风控参数。

5 是个约定,不是标定出来的;但"1 轮不够"是确定的,而在没有依据时给出一个
沉默的空结果,比给出一个有依据模样的数字诚实。
"""

ZERO_THRESHOLD = 0.0
"""永远把 0 放进候选里。

**分位数取不到它,而它恰恰是最该被看到的那一个。** 分位数只能落在历史打分
的范围之内——全池打分都是负的时候(整个门槛功能就是为这种情况做的),最高
的候选也还是个负数,于是"只做预测会涨的"这个选项根本不会出现在表上。

0 不是一个凭空挑的数,它是符号的分界:**模型认为会涨还是会跌**。这个含义
不随打分尺度变化,所以把它写死是安全的,而写死 0.001 不是。
"""

CANDIDATE_QUANTILES = (0.50, 0.70, 0.80, 0.90, 0.95)
"""候选门槛取在哪些分位上。

**都在中位数以上。** 门槛低于中位数时几乎拦不掉什么(top-N 本来就只挑最高
的那几个),列出来只是占地方;真正需要权衡的区间在高分位那一头。
"""


@dataclass(frozen=True)
class ThresholdOutcome:
    """一个候选门槛在历史上的表现。"""

    threshold: float

    rounds: int
    """回放了多少轮。"""

    flat_rounds: int
    """其中多少轮会完全空仓。"""

    avg_gross: float
    """平均总敞口,1.0 表示满仓。

    **这是这张表里最该看的一个数。** "空仓轮数"只数极端情况,而门槛更常见的
    作用是让某几个名额空着——那部分不会体现在空仓轮数里,却实实在在改变了
    这个策略承担多少风险。
    """


def _gross(weights: dict[str, Decimal]) -> float:
    return float(sum(abs(w) for w in weights.values()))


def candidate_thresholds(rounds: list[dict[str, float]]) -> list[float]:
    """从历史打分里取出一组候选门槛。

    用全部打分而不是只用被选中的那些:门槛是拿来跟**候选人**比的,而候选人
    就是全池。

    打分少于两个时返回空——分位数在一个样本上没有意义,与其给一个假装有
    根据的数字,不如什么都不给。
    """
    values = [score for scores in rounds for score in scores.values()]
    if len(values) < 2:
        return []
    # `quantiles(n=100)` 给出 99 个百分位切点,索引 i 对应第 i+1 百分位。
    percentiles = quantiles(values, n=100, method="inclusive")
    picked = [percentiles[round(q * 100) - 1] for q in CANDIDATE_QUANTILES]
    # 分位数可能撞在一起(打分离散度小的时候),去重后仍按从低到高排列。
    return sorted({*picked, ZERO_THRESHOLD})


def preview(
    rounds: list[dict[str, float]],
    *,
    top_n: int,
    allow_short: bool,
    thresholds: list[float] | None = None,
) -> list[ThresholdOutcome]:
    """把候选门槛拿到历史上重放。

    `rounds` 是历次 tick 的全池打分,顺序无关紧要——这里问的是"这些行情里
    有多少会被拦下",不是"什么时候被拦下"。

    没有历史(新账户、或者打分留痕上线之前的账户)就返回空列表,不编造。
    """
    if thresholds is None and len(rounds) < MIN_SCORED_ROUNDS:
        return []
    if not rounds:
        return []
    candidates = candidate_thresholds(rounds) if thresholds is None else sorted(thresholds)
    if not candidates:
        return []

    outcomes: list[ThresholdOutcome] = []
    for threshold in candidates:
        grosses = [
            _gross(rank_targets(scores, top_n=top_n, allow_short=allow_short, min_score=threshold))
            for scores in rounds
        ]
        outcome = ThresholdOutcome(
            threshold=threshold,
            rounds=len(grosses),
            flat_rounds=sum(1 for g in grosses if g == 0.0),
            avg_gross=sum(grosses) / len(grosses),
        )
        # **效果相同的候选只留一个(留最低的那个)。** 分位数挤在一起时会
        # 产出好几个结果完全一样的门槛,一行行列出来只会让人以为它们有
        # 区别。留最低的:历史只证明了"这个力度的过滤发生过",说更高的门槛
        # 同样安全是在向数据之外外推。
        if outcomes and (
            outcomes[-1].flat_rounds == outcome.flat_rounds
            and outcomes[-1].avg_gross == outcome.avg_gross
        ):
            continue
        outcomes.append(outcome)
    return outcomes
