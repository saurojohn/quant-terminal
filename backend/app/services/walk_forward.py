"""Walk-forward 切分(功能 #6)。

**这一层要解决的问题**:在此之前,一个模型只在固定的 `[train_start,
train_end]` 上训练一次,只在固定的 `[val_start, val_end]` 上评估一次,
拿到的"样本外表现"是**一个窗口的一次观测**。一个窗口可能恰好赶上一段
趋势行情,也可能恰好赶上一段震荡——单看它分不出"这个模型有效"和"这段
行情碰巧适合它"。自动调仓正是拿这个模型的预测在真金白银地下单,这个
区别不是学术性的。

Walk-forward 把验证区间切成 K 段,**每一段都用它之前的数据训练、在它
自己身上评估**,得到 K 个互相独立的样本外观测。K 个数一起看,才能回答
"表现稳不稳定"这个单窗口回答不了的问题。

**K = 1 时这里的输出与切分前完全一致**,不是"近似一致"——见
`build_folds` 里 embargo 的推导。所以这不是在旧路径旁边加一条新路径,
而是把旧路径变成了新路径的一个特例。

纯函数,只算时间边界,不碰数据库、不碰 pandas。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.models.ml import WalkForwardScheme

__all__ = [
    "MAX_WALK_FORWARD_FOLDS",
    "FoldWindow",
    "WalkForwardError",
    "WalkForwardScheme",
    "build_folds",
    "embargo_is_sufficient",
]

MAX_WALK_FORWARD_FOLDS = 12
"""折数上限。

每一折都要单独 `fit` 一次,而特征矩阵只组装一遍——所以成本大致与折数
成正比,不像参数扫描那样是完整回测的倍数。上限主要是防止把验证区间切得
过碎:切成几十段之后每段只剩几个横截面,IC 的样本量小到算出来的数没有
意义。"""


class WalkForwardError(ValueError):
    """切分参数本身不合法(折数超限、区间切完之后为空等)。"""


@dataclass(frozen=True)
class FoldWindow:
    """一折的四个时间边界。`train_end` 已经扣掉 embargo。"""

    index: int
    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime


def build_folds(
    *,
    train_start: datetime,
    train_end: datetime,
    val_start: datetime,
    val_end: datetime,
    folds: int,
    scheme: WalkForwardScheme,
) -> list[FoldWindow]:
    """把 `[val_start, val_end]` 等分成 `folds` 段测试窗口,给每段配一个
    训练窗口。

    **embargo 是推导出来的,不是新加的参数**:`val_start - train_end`
    这个间隔本来就是使用者留出的隔离带(schema 强制 `val_start >=
    train_end`,两者之间的空当没有别的用途)。把同一个间隔套用到每一折,
    第 0 折的训练终点算出来正好等于 `train_end` 本身——所以 `folds=1`
    时这个函数的输出与切分前一模一样。

    留 embargo 的理由是标签用的是 `close.shift(-horizon)`:训练窗口最后
    `horizon` 根 bar 的标签看得到窗口之后的价格,不隔开的话测试窗口的
    开头就被训练集"看过"了。**调用方应当另行确认这个间隔不小于
    `target_horizon` 根 bar**——这里不硬拦,因为拦下来会让一批既有配置
    直接跑不了,但泄漏必须被记下来(见 `embargo_is_sufficient`)。
    """
    if folds < 1:
        raise WalkForwardError("折数至少为 1")
    if folds > MAX_WALK_FORWARD_FOLDS:
        raise WalkForwardError(f"折数 {folds} 超过上限 {MAX_WALK_FORWARD_FOLDS}")
    if val_end <= val_start:
        raise WalkForwardError("val_end 必须晚于 val_start")
    if train_end <= train_start:
        raise WalkForwardError("train_end 必须晚于 train_start")
    if val_start < train_end:
        raise WalkForwardError("val_start 不能早于 train_end")

    embargo = val_start - train_end
    train_length = train_end - train_start
    segment = (val_end - val_start) / folds

    windows: list[FoldWindow] = []
    for k in range(folds):
        test_start = val_start + segment * k
        # 最后一折的终点直接用 val_end,不用 `val_start + segment * folds`
        # ——浮点/微秒级的累积误差会让它差几微秒,那会悄悄丢掉最后一根 bar。
        test_end = val_end if k == folds - 1 else val_start + segment * (k + 1)
        # 训练窗口一定非空,不需要再检查一次:`fold_train_end` 等于
        # `train_end + k * segment`(embargo 的定义把 val_start 抵消掉了),
        # 而上面已经要求 `train_end > train_start`;ROLLING 的窗口长度恒为
        # `train_length > 0`。**时间窗口非空不等于窗口里有数据**——那是
        # 另一回事,由调用方拿到切片后自己检查行数。
        fold_train_end = test_start - embargo
        fold_train_start = (
            train_start
            if scheme is WalkForwardScheme.EXPANDING
            else fold_train_end - train_length
        )
        windows.append(
            FoldWindow(
                index=k,
                train_start=fold_train_start,
                train_end=fold_train_end,
                test_start=test_start,
                test_end=test_end,
            )
        )
    return windows


def embargo_is_sufficient(
    *, train_end: datetime, val_start: datetime, target_horizon: int, interval_seconds: int
) -> bool:
    """训练集与测试集之间的隔离带够不够宽。

    不够宽意味着训练窗口末尾那些 bar 的标签(`close.shift(-horizon)`)
    取自测试窗口内部——模型在"样本外"数据上其实已经见过答案,报出来的
    指标会偏乐观。这正是 walk-forward 想要挤掉的那种乐观。
    """
    required = timedelta(seconds=target_horizon * interval_seconds)
    return (val_start - train_end) >= required
