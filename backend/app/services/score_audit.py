"""调仓决策的打分留痕与可读化(纯函数)。

**`auto_trade_runs` 一直只记"这一轮买了什么",答不出"为什么是它"。**
`_rank_targets` 拿模型打分排个序、取前 N 名——这个过程**永远会挑满一个组合**,
哪怕模型对全池所有标的都毫无信心。三周后回头看一行"做多 DOGE 25%",分不清:

  (a) 模型确实看好 DOGE(它的分显著高于全池),还是
  (b) DOGE 只是一堆烂分里最不烂的那个。

两种情况的处理完全相反:(a) 没什么可做的;(b) 说明该加一条"分数不够就空仓"
的门槛,否则策略在没有机会的行情里也会一直满仓换手,白交手续费。

这个模块把一轮的原始打分压成几个能一眼看懂的数,**但原始打分本身仍然整份
落库**——摘要是为了看,不是为了替代原始记录:门槛该定在哪、第 3 名和第 4 名
差多少,这些问题只有回到原始分才答得了。

**这里刻意不提供"这一轮有没有信心"的判定。** 写过一版 `has_conviction()`,
用 `edge / dispersion` 是否超过某个阈值来判断,测的时候才发现它衡量的根本
不是信心:top-N 取的是样本里最大的那几个,而任何样本的最大值本来就必然
高于均值——哪怕分数完全是掷骰子掷出来的。那个比值主要由 `top_n` 和池子大小
决定,几乎恒定,给噪声也会判"有信心"。一个看起来很有道理、实际什么都没
测量的指标,比没有这个指标更糟,因为人会照着它做决定。

真要回答"模型此刻是不是没观点",得拿今天的分布跟这个账户自己的历史比
(现在原始打分逐轮落库了,这件事才做得了),而不是跟一个凭空定的阈值比。
"""

from dataclasses import dataclass
from statistics import fmean, pstdev


@dataclass(frozen=True)
class ScoreSummary:
    """一轮打分的可读摘要。"""

    universe_size: int
    selected_size: int

    selected_mean: float
    """被选中标的的平均分。"""

    universe_mean: float
    """全池平均分。"""

    edge: float
    """`selected_mean - universe_mean`,即"选出来的这批比随便挑好多少"。

    **只能和这个账户自己的历史比,不能和一个绝对阈值比。** top-N 取的是
    样本最大值那几个,而任何样本的最大值本来就必然高于它的均值——哪怕分数
    完全是噪声。所以"edge > 某个数"永远会成立,它衡量不出模型有没有信心。
    有意义的读法是:今天的 edge 比这个账户平时低了很多,说明模型此刻比
    平常犹豫。
    """

    dispersion: float
    """全池打分的标准差(总体标准差,不是样本)。

    `edge` 单独看没有尺度:0.002 的 edge 在分数普遍分布于 ±0.001 的一天里
    是很强的信号,在普遍 ±0.05 的一天里则什么都不是。
    """

    top_symbol: str
    top_score: float
    bottom_symbol: str
    bottom_score: float


def summarise(scores: dict[str, float], selected: list[str]) -> ScoreSummary | None:
    """把一轮的原始打分压成摘要。

    `selected` 是最终进了组合的标的(多空两边都算——两边都是"模型有观点"
    的表达,只是方向相反)。传进来的标的若不在 `scores` 里就忽略:目标权重
    里可能有因为行情缺失而被跳过、根本没打上分的标的。

    打分为空返回 `None`,不返回一个全 0 的摘要——"没打分"和"打了分但都是 0"
    是两件不同的事,后者说明模型在正常工作只是没有观点。
    """
    if not scores:
        return None

    values = list(scores.values())
    picked = [scores[s] for s in selected if s in scores]
    universe_mean = fmean(values)
    # 一个标的的池子里 pstdev 是 0(而 stdev 会直接抛异常)——0 在这里是
    # 正确答案:没有离散度可言。
    dispersion = pstdev(values) if len(values) > 1 else 0.0
    selected_mean = fmean(picked) if picked else universe_mean

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return ScoreSummary(
        universe_size=len(scores),
        selected_size=len(picked),
        selected_mean=selected_mean,
        universe_mean=universe_mean,
        edge=selected_mean - universe_mean,
        dispersion=dispersion,
        top_symbol=ranked[0][0],
        top_score=ranked[0][1],
        bottom_symbol=ranked[-1][0],
        bottom_score=ranked[-1][1],
    )
