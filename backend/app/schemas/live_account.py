"""实盘账户 API 的请求/响应模型(实盘 Phase 1)。

`api_key`/`api_secret` 只出现在 `LiveAccountCreate`(写入请求体),`Live
AccountOut` 不含任何凭据字段——与 `app/schemas/auth.py` 里 `RegisterRequest.
password`/`UserOut` 同一个"只写不读"的既有先例。
"""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.domain.enums import MarginMode, PositionMode
from app.schemas.paper import FeeConfigIn

LiveExchangeName = Literal["gateio", "binance", "okx", "bybit"]
"""各适配器模块里 `EXCHANGE_NAME` 常量对应的稳定标识——用 `Literal` 而非
裸 `str`,建账户时传错交易所名字要在请求校验阶段就拒绝,不能留到调用
适配器时才发现。

**这份名单必须与 `live_adapter_factory.SUPPORTED_LIVE_EXCHANGES` 一致**
(`tests/test_live_account_api.py` 有一条测试钉住这个等价关系):两边不
一致意味着要么建得出一个永远构造不出适配器的账户,要么有一家交易所接好了
却建不了账户。"""


class LiveAccountCreate(BaseModel):
    name: str = Field(min_length=1)
    exchange: LiveExchangeName
    settle_currency: str = "USDT"
    margin_mode: MarginMode = MarginMode.CROSS
    position_mode: PositionMode = PositionMode.ONE_WAY
    fee_config: FeeConfigIn
    api_key: str = Field(min_length=1)
    api_secret: str = Field(min_length=1)
    api_passphrase: str | None = Field(
        default=None,
        description=(
            "签名的第三个要素,只有 OKX 需要(创建 API Key 时自己设的那串字符);"
            "其余交易所留空。默认 None 而不是空串——'这家不需要'与'用户忘了填'"
            "必须可区分"
        ),
    )
    is_testnet: bool
    """无默认值,强制前端做一次用户主动勾选——理由见
    `app.models.account.ExchangeCredential.is_testnet`。"""


class LiveAccountOut(BaseModel):
    id: int
    name: str
    exchange: str
    settle_currency: str
    margin_mode: MarginMode
    position_mode: PositionMode
    wallet_balance: Decimal
    maker_fee: Decimal
    taker_fee: Decimal
    liquidation_fee_rate: Decimal
    is_testnet: bool


class TestConnectionOut(BaseModel):
    """`POST .../test-connection` 的响应——只读,不下单(见 API 端点文档)。"""

    ok: bool
    currency: str
    total: Decimal
    free: Decimal
    used: Decimal
