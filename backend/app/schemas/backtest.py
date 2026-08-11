"""回测任务 API 的请求/响应模型(Task 21)。

`Decimal` 保持 pydantic 默认的字符串序列化——与 `app/schemas/market.py`
同样的理由:经 float 中间态会引入原本不存在的误差。
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from app.exchanges.retention import INTERVAL_SECONDS
from app.models.strategy import BacktestStatus


class FeeConfigIn(BaseModel):
    """**没有默认值不是疏漏。** 手续费是交易所与账户等级特有的,内核和
    这层 API 都不该替用户猜一个数字——猜错了看起来跑通了,结果却是错的。
    """

    maker_fee: Decimal
    taker_fee: Decimal
    liquidation_fee_rate: Decimal = Field(
        default=Decimal(0),
        description=(
            "强平价公式里预留的平仓手续费率,默认 0(不预留)。"
            "Gate.io 官方文档(2025-08-19 版《Estimated Liquidation Price and "
            "Bankruptcy Price Calculations》,逐仓公式 Est. Liq. Price = "
            "(Entry ± Margin/ContractMultiplier/Amount) / [1 ± (MMR + Taker Fee Rate)]，"
            "官方算例用的正是 0.00075)已实测确认 Gate.io 的强平价**预留**该项——"
            "要对齐 Gate.io 真实强平价,请把这个字段设成合约的 taker 基准费率"
            "(BTC/USDT:USDT 实测为 0.00075)。Binance 官方公式没有这一项，"
            "对齐 Binance 时留 0 即可。"
        ),
    )


class SlippageConfigIn(BaseModel):
    bps: Decimal = Decimal(0)


class BacktestCreate(BaseModel):
    strategy_key: str = Field(description="策略注册表 key,取值见 GET /api/strategies")
    strategy_params: dict[str, Any] = Field(default_factory=dict)

    exchange: str
    symbols: list[str] = Field(min_length=1, max_length=2000)
    interval: str = "1h"

    start: datetime
    end: datetime
    initial_capital: Decimal

    leverage: int = Field(default=1, gt=0, description="新开仓位的保证金杠杆倍数")

    fee_config: FeeConfigIn
    slippage_config: SlippageConfigIn = Field(default_factory=SlippageConfigIn)

    @field_validator("initial_capital")
    @classmethod
    def _positive_capital(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("initial_capital 必须为正")
        return value

    @field_validator("interval")
    @classmethod
    def _known_interval(cls, value: str) -> str:
        if value not in INTERVAL_SECONDS:
            raise ValueError(f"未知周期 {value!r},可选:{', '.join(sorted(INTERVAL_SECONDS))}")
        return value

    @model_validator(mode="after")
    def _end_after_start(self) -> "BacktestCreate":
        if self.end <= self.start:
            raise ValueError("end 必须晚于 start")
        return self


class BacktestSummaryOut(BaseModel):
    id: int
    status: BacktestStatus
    progress_pct: int
    strategy_id: int
    universe_id: int
    start: datetime
    end: datetime
    initial_capital: Decimal
    created_at: datetime
    finished_at: datetime | None
    error: str | None


class BacktestDetailOut(BacktestSummaryOut):
    params: dict[str, Any]
    fee_config: dict[str, Any]
    slippage_config: dict[str, Any]
    result: dict[str, Any] | None = None


class StrategyOut(BaseModel):
    key: str
    display_name: str
    description: str
    params_schema: dict[str, Any]
