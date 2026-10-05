"""训练数据组装(Phase A)。

把"已注册因子在历史某些时间点的值"当模型特征、"未来收益率"当标签,拼出
一张可以直接喂给 sklearn 的宽表。**这不是重新发明一套无未来函数的原始
特征管线**——直接复用 `app/services/factor_engine.py::compute_and_store_factors`
已经解决的 point-in-time 正确性(`end=ts` 那套机制)与
`app/factors/evaluation.py::forward_returns`,组装逻辑本身与
`app/api/factors.py::run_factor_eval` 取数据那一段几乎同构,唯一的区别是
这里要按时间切出训练/验证两段,而不是把整个区间都当评价窗口。

**训练/验证切分是纯时间截断,不是随机打乱**——时间序列数据用随机切分
会把未来信息漏进训练集。`val_start` 必须 `>= train_end`;因为
`forward_returns` 用 `close.shift(-horizon)`,`train_end` 附近的标签会
看到 `train_end + horizon` 根 bar 之后的价格,`val_start` 再往后留
`horizon` 根 bar 的 embargo 更严谨——这里只做前者的硬校验,embargo 留给
调用方按 `target_horizon` 自己决定训练窗口的收尾时间。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from app.exchanges.retention import INTERVAL_SECONDS
from app.factors.evaluation import forward_returns
from app.factors.registry import UnknownFactorError, get_factor
from app.models.ml import MLModelRun
from app.repositories.factor import FactorRepository
from app.repositories.market_data import MarketDataRepository
from app.services.factor_engine import compute_and_store_factors
from app.services.universe_resolution import resolve_universe_members

MAX_SAMPLE_TIMESTAMPS = 500
"""与 `run_factor_eval` 同一个上限,同一个理由:防止一次请求触发过多轮
`compute_and_store_factors` 回填。"""

_LABEL_COLUMN = "__label__"


class TrainingDataError(ValueError):
    """训练数据组装阶段发现的、用户可读的错误(标的池为空、时间切分不合法等)。"""


@dataclass(frozen=True)
class TrainingMatrix:
    X_train: pd.DataFrame
    y_train: pd.Series
    X_val: pd.DataFrame
    y_val: pd.Series
    feature_names: list[str]
    """列顺序——训练与推理必须用同一个顺序喂给模型。"""


@dataclass(frozen=True)
class TrainingPanel:
    """整个区间的特征 + 标签,索引是 `(ts, symbol)` 复合索引。

    切分成训练/测试之前的原料。walk-forward 的每一折都从同一块面板上切,
    所以取数只发生一次(见 `assemble_panel`)。
    """

    frame: pd.DataFrame
    feature_names: list[str]


def _sample_timestamps(start: datetime, end: datetime, interval_hours: int) -> list[datetime]:
    timestamps = []
    cursor = start
    step = timedelta(hours=interval_hours)
    while cursor <= end:
        timestamps.append(cursor)
        cursor += step
    if len(timestamps) > MAX_SAMPLE_TIMESTAMPS:
        raise TrainingDataError(
            f"采样点数 {len(timestamps)} 超过上限 {MAX_SAMPLE_TIMESTAMPS},"
            "请缩小训练/验证区间或调大 sample_interval_hours"
        )
    return timestamps


async def assemble_panel(session: AsyncSession, user_id: int, run: MLModelRun) -> TrainingPanel:
    """把整个 `[train_start, val_end]` 区间的特征与标签拼成一块面板。

    **贵的部分全在这里,而且只做一遍**:逐时间点算因子、拉 K 线、拼宽表。
    训练/测试怎么切是之后 `slice_matrix` 的事——walk-forward 有十几折也
    只组装一次。
    """
    if run.val_start < run.train_end:
        raise TrainingDataError(
            "val_start 必须不早于 train_end——验证集不能与训练集在时间上重叠,"
            "否则模型会在看过的数据上被评估。"
        )

    for name in run.feature_factor_names:
        try:
            get_factor(name)
        except UnknownFactorError as exc:
            raise TrainingDataError(str(exc)) from exc

    universe = await resolve_universe_members(run.universe_id, None, run.val_end, session, user_id)
    if not universe:
        raise TrainingDataError("标的池为空")

    timestamps = _sample_timestamps(run.train_start, run.val_end, run.sample_interval_hours)
    for ts in timestamps:
        await compute_and_store_factors(session, list(universe.keys()), run.interval, ts)
    await session.commit()

    factor_repo = FactorRepository(session)
    market_repo = MarketDataRepository(session)

    # 每个特征因子各自的宽表(index=ts, columns=symbol),与
    # `run_factor_eval` 里 `factor_wide` 的构造方式完全一致。
    feature_panels: dict[str, pd.DataFrame] = {}
    for factor_name in run.feature_factor_names:
        wide: dict[str, pd.Series] = {}
        for instrument_id, ref in universe.items():
            series = await factor_repo.load_series(
                instrument_id, factor_name, start=run.train_start, end=run.val_end
            )
            wide[ref.symbol] = pd.Series({r.ts: r.value for r in series})
        feature_panels[factor_name] = pd.DataFrame(wide)

    # 收盘价宽表——往后多拉 `target_horizon` 根 bar,`forward_returns` 的
    # `shift(-horizon)` 才有数据可用,不然 `val_end` 附近的标签全是 NaN。
    close_wide: dict[str, pd.Series] = {}
    interval_seconds = INTERVAL_SECONDS.get(run.interval)
    if interval_seconds is None:
        raise TrainingDataError(f"不支持的周期:{run.interval!r}")
    horizon_buffer = timedelta(seconds=run.target_horizon * interval_seconds)
    for instrument_id, ref in universe.items():
        klines = await market_repo.load_klines(
            instrument_id, run.interval, start=run.train_start, end=run.val_end + horizon_buffer
        )
        close_wide[ref.symbol] = pd.Series({k.open_time: float(k.close) for k in klines})
    close_panel = pd.DataFrame(close_wide)
    returns = forward_returns(close_panel, horizon=run.target_horizon)

    # 按 (ts, symbol) 对齐——同一手法 `app/factors/evaluation.py::
    # factor_correlation_matrix` 已经用过:每个因子面板 `.stack()` 成
    # 复合索引 Series 再拼表,保证配对的是"同一时刻、同一标的"的值,
    # 不是先按时间或标的取均值再比较那种会抹掉横截面结构的做法。
    stacked_features = {name: panel.stack() for name, panel in feature_panels.items()}
    combined = pd.DataFrame(stacked_features)
    combined[_LABEL_COLUMN] = returns.stack()
    combined = combined.dropna()

    return TrainingPanel(frame=combined, feature_names=list(run.feature_factor_names))


def slice_matrix(
    panel: TrainingPanel,
    *,
    train_start: datetime,
    train_end: datetime,
    test_start: datetime,
    test_end: datetime,
) -> TrainingMatrix:
    """按四个时间边界从整块面板里切出一折的训练/测试矩阵。

    **纯切片,不碰数据库**——walk-forward 的每一折都调它一次,而昂贵的
    那部分(逐时间点算因子、拉 K 线、拼宽表)在 `assemble_panel` 里只做
    一遍。折数从 1 涨到 12,多出来的成本只有 12 次 `fit`,不是 12 遍取数。

    **训练窗口闭区间,测试窗口左开右闭**(`(test_start, test_end]`)。
    不留隔离带时 `train_end == test_start`,两边都闭的话那一刻的样本会
    **同时进训练集和测试集**——模型在自己训练过的行上被评估,指标偏乐观。
    这个重叠只有一个时间点,恰恰因此极难被发现:切分之前的代码就是两边
    都闭,既有测试没抓到它纯粹是因为采样步长正好跳过了边界那一刻。

    左开还顺带保证相邻两折的测试窗口不重叠,同一段数据不会在汇总时被
    计入两折。
    """
    ts_level = panel.frame.index.get_level_values(0)
    train_rows = panel.frame[(ts_level >= train_start) & (ts_level <= train_end)]
    test_rows = panel.frame[(ts_level > test_start) & (ts_level <= test_end)]
    return TrainingMatrix(
        X_train=train_rows[panel.feature_names],
        y_train=train_rows[_LABEL_COLUMN],
        X_val=test_rows[panel.feature_names],
        y_val=test_rows[_LABEL_COLUMN],
        feature_names=panel.feature_names,
    )


async def assemble_training_matrix(
    session: AsyncSession, user_id: int, run: MLModelRun
) -> TrainingMatrix:
    """单折(`walk_forward_folds = 1`)的训练矩阵——保留这个入口是因为
    它就是切分前的语义,而且 `train_start` 到 `train_end` 是左开的:
    切分后的等价写法用 `>= train_start`,对第 0 折结果相同。"""
    panel = await assemble_panel(session, user_id, run)
    return slice_matrix(
        panel,
        train_start=run.train_start,
        train_end=run.train_end,
        test_start=run.val_start,
        test_end=run.val_end,
    )
