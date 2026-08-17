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


def _dedupe(values: list[Any]) -> list[Any]:
    """保序去重。取值可能是 `list`/`dict` 这类不可哈希的东西(参数 schema
    不禁止),所以用线性比较而不是 `set`——网格取值数量本来就很小。"""
    out: list[Any] = []
    for value in values:
        if value not in out:
            out.append(value)
    return out
