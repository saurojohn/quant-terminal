"""参数网格展开(功能 #5:参数扫描)。

一次"扫描"就是**同一份回测配置 × 一组策略参数取值的笛卡尔积**,展开成
若干次普通回测。这里只负责展开这一件纯粹的事,不碰数据库、不入队——
展开逻辑值得单独可测,因为组合数爆炸和取值去重都是容易写错的地方。

**为什么扫描的是策略参数而不是任意字段**:`top_n`/`lookback`/`rebalance`
这些有 `params_schema` 描述类型与合法范围(`app/strategies/registry.py`),
每个网格点在入队前都能用同一套校验跑一遍;而手续费/初始资金/时间区间
改了就不是"同一个实验的不同参数"了,是另一个实验。杠杆没有放进来是同
样的理由——它属于组合层而不是策略层,想比不同杠杆下的表现,直接建两个
扫描更诚实,不会让"这一格是哪个杠杆"混进策略参数表里。
"""

from itertools import product
from typing import Any

MAX_SWEEP_POINTS = 64
"""一次扫描最多展开多少个网格点。

**这个上限存在的理由是成本,不是技术限制**:每个点都是一次完整回测,
要把整个标的池的 K 线读出来跑一遍。三个参数各取五档就是 125 次,提交的
人多半没意识到自己按下的是这么大一个按钮——与其让它跑几十分钟占满
worker,不如在提交时就拒绝并把组合数报出来。
"""


COST_AXES: dict[str, tuple[str, str]] = {
    "slippage.bps": ("slippage", "bps"),
    "slippage.impact_bps_at_full_bar": ("slippage", "impact_bps_at_full_bar"),
    "fee.taker_fee": ("fee", "taker_fee"),
    "fee.maker_fee": ("fee", "maker_fee"),
}
"""可以被扫的**成本**轴。键是给用户看的名字,值是 `(哪份配置, 字段名)`。

**为什么成本可以扫,而时间区间/初始资金不行。** 这个模块开头写着"手续费/
初始资金/时间区间改了就不是同一个实验"——那句话对**初始资金**和**标的池**
仍然成立,但对交易成本不成立,而且恰恰相反:

真实滑点是这个系统里**唯一一个用户自己也不确定的输入**。`FeeConfigIn` 拒绝
给默认值的理由是"猜错了看起来跑通了、结果却是错的";`tasks/todo.md` 里
"滑点 bps 取值"至今是一处留白。既然这个数注定不确定,研究流程里就该有一步是
"在一段区间上都试一遍,看结论在哪一档翻转",而不是挑一个数跑一次然后当真。

高换手策略的夏普对成本几乎是线性衰减的:5bp 到 20bp 完全可能把 1.2 打到 0
以下。**那不是"另一个实验",那是同一个实验在问它自己还剩多少。**
"""


class SweepGridError(ValueError):
    """网格本身不合法(空、取值重复、组合数超限)。"""


def expand_grid(grid: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """把 `{参数名: [取值...]}` 展开成一列参数字典。

    返回顺序是确定的:按参数名排序后做笛卡尔积,最后一个参数变化最快。
    确定的顺序意味着同一份网格提交两次得到的点顺序一致,对着结果表比对
    时不会因为顺序抖动而看错行。
    """
    if not grid:
        raise SweepGridError("参数网格为空,至少要有一个参数")

    names = sorted(grid)
    axes: list[list[Any]] = []
    for name in names:
        values = grid[name]
        if not values:
            raise SweepGridError(f"参数 {name!r} 没有给出任何取值")
        # 重复取值会让同一组参数被跑两遍、在结果表里出现两行一模一样的东西
        # ——这不是用户想要的,而且照跑的话浪费的是成倍的时间。
        deduped = _dedupe(values)
        if len(deduped) != len(values):
            raise SweepGridError(f"参数 {name!r} 的取值有重复")
        axes.append(deduped)

    total = 1
    for axis in axes:
        total *= len(axis)
    if total > MAX_SWEEP_POINTS:
        raise SweepGridError(
            f"网格会展开成 {total} 个点,超过上限 {MAX_SWEEP_POINTS}——"
            "每个点都是一次完整回测,请缩小取值范围或拆成多次扫描"
        )

    return [dict(zip(names, combo, strict=True)) for combo in product(*axes)]


def expand_cost_grid(cost_grid: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """把成本网格展开成一列 `{轴名: 取值}`,规则与 `expand_grid` 完全一致
    (排序、去重、空轴报错)。空网格返回 `[{}]` —— **一个"什么都不改"的点**,
    这样调用方可以无条件地做笛卡尔积,不用为"有没有成本轴"分两条路。
    """
    if not cost_grid:
        return [{}]

    unknown = sorted(set(cost_grid) - set(COST_AXES))
    if unknown:
        raise SweepGridError(
            f"不能扫这些字段:{'、'.join(unknown)}。可扫的成本轴:"
            f"{', '.join(sorted(COST_AXES))}"
        )
    return expand_grid(cost_grid)


def apply_cost_point(
    point: dict[str, Any],
    fee_config: dict[str, Any],
    slippage_config: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """把一个成本网格点覆盖到这一格自己的费率/滑点配置上。

    返回**新的字典**,不改入参——调用方拿同一份基础配置给几十个网格点用,
    就地改会让后面的点继承前面点的值,而且这种错在结果表上看起来完全正常。
    """
    fees = dict(fee_config)
    slippage = dict(slippage_config)
    for axis, value in point.items():
        group, field = COST_AXES[axis]
        target = fees if group == "fee" else slippage
        target[field] = value
    return fees, slippage


def _dedupe(values: list[Any]) -> list[Any]:
    """保序去重。取值可能是 `list`/`dict` 这类不可哈希的东西(参数 schema
    不禁止),所以用线性比较而不是 `set`——网格取值数量本来就很小。"""
    out: list[Any] = []
    for value in values:
        if value not in out:
            out.append(value)
    return out
