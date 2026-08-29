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

from datetime import datetime, timedelta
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


MAX_SWEEP_WINDOWS = 12
"""一次扫描最多切成几个样本外窗口。

上限比 `MAX_SWEEP_POINTS` 小得多,理由不是成本而是**统计意义**:把两年切成
12 段,每段两个月,多数策略在两个月里的样本量已经小到夏普基本是噪声。切得
越碎,"每一段都赚"看起来越难得,实际上只是越来越像在读随机数。
"""


class SweepWindowError(ValueError):
    """窗口切分本身不合法(段数越界、区间太短、切完每段装不下几根 bar)。"""


def split_windows(
    start: datetime,
    end: datetime,
    count: int,
    interval_delta: timedelta,
    *,
    min_bars_per_window: int = 200,
) -> list[tuple[datetime, datetime]]:
    """把 `[start, end]` 等分成 `count` 段**互不重叠**的连续窗口。

    这是"多窗口样本外"的全部数学。它单独存在是因为两件容易写错的事:

    **1. 边界那根 bar 不能属于两段。** `load_klines` 两端都是闭区间
    (`open_time >= start` 且 `<= end`),照直切出来的 `[a,b]`、`[b,c]` 会
    共用 `b` 那根 —— 一个自称"样本外"的功能里出现重叠样本,哪怕只有一根,
    也正好是它最不该犯的错。所以除最后一段外,每段的右端点退一个 `interval`。

    **2. 累积漂移。** 每段都用 `start + i * 段长` 从头算,而不是"上一段的
    终点 + 段长" —— 后者会把每次除法的余数一路攒到最后一段上。最后一段的
    右端点直接钉死在 `end`,余数落在那里,而且只落在那里。
    """
    if count < 1:
        raise SweepWindowError(f"窗口数必须为正,收到 {count}")
    if count > MAX_SWEEP_WINDOWS:
        raise SweepWindowError(f"窗口数 {count} 超过上限 {MAX_SWEEP_WINDOWS}")
    if end <= start:
        raise SweepWindowError("结束时间必须晚于开始时间")

    span = end - start
    # **不是"能不能切开",是"切完还剩不剩得下一次回测"。** 每段都要重新
    # 预热(数据从这一段自己的 start 读起,`ctx.history()` 越界返回更短的
    # 数组),段太短的话每段里真正在交易的部分就只剩个零头,算出来的夏普
    # 是在量预热期而不是量策略。
    #
    # **`count == 1` 时不查。** 这一条约束是"切开"带来的,没切就不该管:
    # 用它去拦一个整段跑的短区间回测,等于借着新功能给旧路径加了一条新
    # 门槛——那种区间此前一直能跑,而且用户根本没要求切分。
    bars_per_window = span // interval_delta // count
    if count > 1 and bars_per_window < min_bars_per_window:
        raise SweepWindowError(
            f"切成 {count} 段后每段只有约 {bars_per_window} 根 bar,"
            f"少于 {min_bars_per_window} 根——每段都要重新预热,"
            "这么短的窗口量到的主要是预热期。请缩小段数或拉长区间"
        )

    step = span / count
    windows: list[tuple[datetime, datetime]] = []
    for i in range(count):
        w_start = start + step * i
        w_end = end if i == count - 1 else start + step * (i + 1) - interval_delta
        windows.append((w_start, w_end))
    return windows


def window_label(index: int, count: int, window: tuple[datetime, datetime]) -> str:
    """结果表那一列里显示的东西。带上序号和区间两样:只有序号看不出这段
    是什么行情,只有日期在十几行里又对不齐顺序。

    **带上小时不是啰嗦。** 只截到日期的话,实测三段会显示成
    `…→2025-11-05` / `2025-11-05→…` —— 读起来像是两段共用了一天,而这个
    功能的全部卖点就是它们不重叠。真实边界是 07:00 与 08:00,差一根 bar;
    把那一位显示出来,表自己就证明了这件事。
    """
    w_start, w_end = window
    return f"{index + 1}/{count} {w_start:%Y-%m-%d %H:%M}→{w_end:%Y-%m-%d %H:%M}"


WINDOW_AXIS = "window"
"""窗口在 `sweep.grid` / 每个点的 `params` 里用的键。

单独取个名字而不是到处写字面量:前端要靠它认出"这一列是窗口,不是参数",
好把排序按钮从这一列上拿掉——**按夏普给窗口排序是这个功能唯一真正的误用
方式**(窗口不是候选项,没有"最好的那一段"这回事)。
"""
