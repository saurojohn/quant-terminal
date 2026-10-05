"""因子查询与选股 API 的请求/响应模型(Task 29)。

因子值用 `float`,不是 `Decimal`——与 `app.models.market_data.FactorValue`
同一个理由(DESIGN.md §5.4 注:因子是统计量,不是资金,允许 float)。
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class InstrumentRef(BaseModel):
    exchange: str
    symbol: str


class FactorOut(BaseModel):
    name: str
    description: str
    lookback: int


class FactorValueOut(BaseModel):
    factor_name: str
    ts: datetime
    value: float
    rank_pct: float | None


class InstrumentFactorsOut(BaseModel):
    exchange: str
    symbol: str
    values: list[FactorValueOut]


class ScreenerCondition(BaseModel):
    factor_name: str
    op: Literal["gt", "gte", "lt", "lte", "eq"] | None = None
    threshold: float | None = None
    min_quantile: float | None = Field(default=None, ge=0, le=1)
    max_quantile: float | None = Field(default=None, ge=0, le=1)


class ScreenerSort(BaseModel):
    factor_name: str
    descending: bool = True


class ScreenerRequest(BaseModel):
    universe_id: int | None = None
    members: list[InstrumentRef] | None = Field(default=None, max_length=2000)
    """`universe_id`/`members` 二选一:给 `universe_id` 则按 `ts` 解析
    point-in-time 成分,给 `members` 则直接按显式列表筛选(与
    `UniverseCreate` 同一约定,回测提交时也接受这两种输入方式之一)。
    """

    ts: datetime | None = None
    """不填则取当前时刻——筛选"现在"的标的池是最常见的用法。"""

    interval: str = "1h"

    expression: str | None = Field(default=None, max_length=500)
    """筛选表达式,比如 `momentum_7 / volatility_20 > 2 and rank(funding_rate) < 0.2`。

    **给了它就忽略 `conditions`/`logic`。** 两套并存不是为了兼容包袱:结构化
    条件在前端做成表单更好点,而表达式能写出结构化条件根本表达不出来的东西
    ——两个因子相比、四则运算、`(A and B) or C` 这种嵌套。谁用哪套由前端
    决定,后端不猜。

    语法与限制见 `app/services/screener_expr.py`。
    """

    conditions: list[ScreenerCondition] = Field(default_factory=list)
    logic: Literal["and", "or"] = "and"
    sort: ScreenerSort | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class ScreenerResultItem(BaseModel):
    exchange: str
    symbol: str
    factors: dict[str, FactorValueOut]


class ScreenerResponse(BaseModel):
    total: int
    page: int
    page_size: int
    results: list[ScreenerResultItem]


class FactorEvalRequest(BaseModel):
    factor_name: str
    universe_id: int | None = None
    members: list[InstrumentRef] | None = Field(default=None, max_length=2000)
    interval: str = "1h"
    start: datetime
    end: datetime
    sample_interval_hours: int = Field(default=24, gt=0)
    horizon: int = Field(default=1, gt=0)
    """主 IC 统计用的前瞻期,以"采样点"计——不是 bar 数。"""

    decay_horizons: list[int] = Field(default_factory=list, max_length=50)
    n_quantiles: int = Field(default=3, gt=0)
    method: Literal["pearson", "spearman"] = "spearman"


class ICSummaryOut(BaseModel):
    mean: float | None
    std: float | None
    ir: float | None
    t_stat: float | None
    p_value: float | None
    sample_periods: int
    avg_cross_section_size: float | None
    ci_low: float | None
    ci_high: float | None
    """全部允许为 null——`summarize_ic` 在样本点 < 2 或方差为 0 时会算出
    `float("nan")`(见 `app/factors/evaluation.py`),序列化成 JSON 后就是
    `null`。之前这里标的是不可空的 `float`,骗过了 mypy 和 OpenAPI 文档,
    实际线上早就在发 `null`——Task 30c 接前端时用真实短窗口请求复现了这个
    落差(2 个采样点、标准差为 0,`ir`/`t_stat`/`p_value` 全是 null),
    这里改成如实反映,前端也要相应地按"可能没有这个统计量"来渲染。
    """


class FactorEvalResponse(BaseModel):
    factor_name: str
    ic_summary: ICSummaryOut
    ic_series: dict[str, float]
    """采样时间 ISO 字符串 -> 该时刻横截面 IC。`ic_summary` 只给聚合统计量
    (均值/IR/t 检验/置信区间),画"IC 时序图"要的是逐点的原始序列——
    `compute_ic_series` 本来就已经算出来了,只是之前没有透出到响应里
    (Task 30c 因子分析页需要它,实测发现,见 tasks/todo.md)。
    """

    quantile_layer_returns: dict[str, dict[str, float]]
    """层号(字符串)-> {采样时间 ISO 字符串 -> 该层平均前瞻收益}。"""

    recommended_n_quantiles: int
    is_n_reasonable: bool
    decay: dict[int, float]
    """持有期(采样点数)-> 该持有期下的平均 IC。请求里没给 `decay_horizons`
    时为空字典,不额外计算。
    """
