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
    max_drawdown_pct: Decimal | None = Field(default=None, gt=0, lt=1)
    """相对历史权益高点的回撤上限(0.15 = 15%)。实盘开启时必填。"""

    max_daily_loss_pct: Decimal | None = Field(default=None, gt=0, lt=1)
    """滚动 24 小时亏损上限(0.10 = 10%)。实盘开启时必填。"""

    max_notional_per_tick: Decimal | None = Field(default=None, gt=0)
    """实盘账户必填(`app/api/auto_trade.py::upsert_auto_trade_config` 强制
    校验),模拟盘账户可以留空——见 `AutoTradeConfig.max_notional_per_tick`
    的文档字符串,不给默认值是故意的。"""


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
    max_notional_per_tick: Decimal | None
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
