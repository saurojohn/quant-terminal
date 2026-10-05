"""模拟盘自动调仓配置 API 的请求/响应模型(Phase D)。

`Decimal` 保持字符串序列化——与 `app/schemas/paper.py` 同样的理由。
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field


class AutoTradeConfigIn(BaseModel):
    model_id: int
    universe_id: int
    enabled: bool = False
    """默认关闭——见 `app.models.auto_trade.AutoTradeConfig.enabled` 的
    文档字符串,`PUT` 请求必须显式传 `true` 才会真的开始自动下单。"""

    top_n: int = Field(default=3, gt=0)
    allow_short: bool = False
    leverage_cap: Decimal = Field(default=Decimal(1), gt=0)
    interval: str = "1h"
    min_rebalance_interval_minutes: int = Field(default=60, gt=0)
    margin_buffer: Decimal = Field(default=Decimal("0.10"), ge=0, lt=1)
    min_weight_change: Decimal = Field(default=Decimal("0.005"), ge=0, lt=1)

    maker_offset_bps: Decimal | None = Field(default=None, ge=0, le=1000)
    """挂单调仓的偏移基点,留空 = 走市价单(默认)。

    **上界 1000bp(10%)不是怕人挂得太远,是挡明显的单位搞错。** 想表达
    「0.05%」的人如果按小数写成 `0.0005`,那是半个基点、几乎贴着盘口;写成
    `5000` 则是挂到 50% 之外,永远不会成交。前者只是激进,后者是这一轮
    静默地什么都不做——把量级离谱的值挡在提交时,比让人几天后才发现策略
    没在交易要好。

    下界 0 而不是"必须为正":0 表示挂在标记价上,是最激进的挂单位置,
    也是一个真实的选择(post-only 会在它变成吃单时拒单兜底)。
    """

    min_score: Decimal | None = Field(default=None)
    """最低分门槛,留空表示关闭。

    **不设上下界。** 打分是模型的原始输出,尺度随算法和特征而变(实测在
    1e-3 量级,但换个目标变量就可能是 1e-1),任何写死的范围校验都会在某个
    合理配置上误伤。负门槛也是合法的——"只要不是太差就做"是一个真实的策略
    立场,不该被表单挡住。
    """

    max_drawdown_pct: Decimal | None = Field(default=None, gt=0, lt=1)
    """相对历史权益高点的回撤上限(0.15 = 15%)。实盘开启时必填。"""

    max_daily_loss_pct: Decimal | None = Field(default=None, gt=0, lt=1)
    """滚动 24 小时亏损上限(0.10 = 10%)。实盘开启时必填。"""

    max_notional_per_tick: Decimal | None = Field(default=None, gt=0)
    """实盘账户必填(`app/api/auto_trade.py::upsert_auto_trade_config` 强制
    校验),模拟盘账户可以留空——见 `AutoTradeConfig.max_notional_per_tick`
    的文档字符串,不给默认值是故意的。"""

    max_bar_participation: Decimal | None = Field(default=None, gt=0, le=10)
    """单个标的的加仓最多占该标的一根 bar 典型成交额的多少(0.1 = 10%)。
    `None` = 不限制。

    上界 10(= 1000%)而不是 1:允许"一单顶十根 bar"这种设定听起来荒唐,
    但流动性极好的标的上确实做得到,而把上界卡在 1 等于替用户判断了他的
    标的池。真正该拦的是把它当百分数填成 `10` 却以为是 10% ——所以文案里
    写死"比例,0.1 = 10%",而不是靠上界去猜用户的意图。
    """


class AutoTradeConfigOut(BaseModel):
    account_id: int
    model_id: int
    universe_id: int
    enabled: bool
    top_n: int
    allow_short: bool
    leverage_cap: Decimal
    interval: str
    min_rebalance_interval_minutes: int
    margin_buffer: Decimal
    min_weight_change: Decimal
    min_score: Decimal | None
    maker_offset_bps: Decimal | None
    max_notional_per_tick: Decimal | None
    max_bar_participation: Decimal | None
    max_drawdown_pct: Decimal | None
    max_daily_loss_pct: Decimal | None
    kill_switch_tripped: bool
    kill_switch_reason: str | None
    last_run_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SkippedAdjustmentOut(BaseModel):
    symbol: str
    reason: str
    target_weight: Decimal
    achieved_weight: Decimal


class ScoreSummaryOut(BaseModel):
    """一轮打分的摘要。原始打分不进列表接口——一个 100 标的的池子 × 50 轮
    就是 5000 个浮点数,而列表页只需要"这一轮大致是什么形状"。要看逐个
    标的的分,走 `/runs/{run_id}/scores`。"""

    universe_size: int
    selected_size: int
    selected_mean: float
    universe_mean: float
    edge: float
    dispersion: float
    top_symbol: str
    top_score: float
    bottom_symbol: str
    bottom_score: float


class RunScoresOut(BaseModel):
    """某一轮的原始打分,按分数降序。"""

    run_id: int
    ts: datetime
    model_id: int | None
    selected: list[str]
    """这一轮进了组合的标的——看分数时要能一眼分出哪些被选中了。"""

    scores: list[tuple[str, float]]


class ThresholdOutcomeOut(BaseModel):
    """一个候选门槛在这个账户历史上的表现。"""

    threshold: float
    rounds: int
    flat_rounds: int
    avg_gross: float


class ThresholdPreviewOut(BaseModel):
    """把候选门槛拿到历史打分上重放的结果。

    `outcomes` 为空表示还没有可回放的历史——打分留痕是最近才加的,在那之前
    的调仓记录里没有分数。这时界面该说"还没有足够的历史",而不是显示一张
    空表让人以为算出来就是没有影响。
    """

    outcomes: list[ThresholdOutcomeOut]
    scored_runs: int
    """有打分记录的轮数。"""


class AutoTradeRunOut(BaseModel):
    id: int
    account_id: int
    ts: datetime
    target_weights: dict[str, Any]
    achieved_weights: dict[str, Any]
    skipped: list[Any]
    scaled_down: Decimal | None
    order_count: int
    error: str | None
    created_at: datetime
    model_id: int | None = None
    score_summary: ScoreSummaryOut | None = None
    """为 None 表示这一轮压根没走到打分那一步(标的池为空/模型不可用/熔断),
    与"打了分但都是 0"是两回事。"""
