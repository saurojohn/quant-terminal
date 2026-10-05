"""从数据库凭据构造认证适配器的共用逻辑。

`app/api/live_accounts.py`(测试连接)与 `app/services/live_engine.py`
(实盘下单,Phase 2)都要走同一套"解密 → 按 `exchange` 选适配器类 →
`authenticated()`"流程——两处各写一份的话,新增一家交易所或改凭据存储
方式时很容易漏改其中一处,所以收口成一个函数。
"""

from typing import Protocol

from app.auth.credential_crypto import decrypt_secret
from app.config import get_settings
from app.exchanges.base import LiveExchangeAdapter
from app.exchanges.binance import BinanceAdapter
from app.exchanges.bybit import BybitAdapter
from app.exchanges.gateio import GateioAdapter
from app.exchanges.okx import OkxAdapter
from app.models.account import Account as AccountRow
from app.models.account import ExchangeCredential as ExchangeCredentialRow


class _AuthenticatedAdapterFactory(Protocol):
    """能用凭据构造出实盘适配器的适配器类。

    用 Protocol 而不是几个具体类的联合类型:联合每加一家交易所就要补一项,
    而且当某个类的 `authenticated` 签名跑偏时,报错发生在调用点、指向的却是
    整个联合,很难看出是哪一家不对。Protocol 让类型检查器直接指出是哪个类
    不满足契约。
    """

    def authenticated(
        self,
        *,
        api_key: str,
        api_secret: str,
        testnet: bool = False,
        passphrase: str | None = None,
    ) -> LiveExchangeAdapter: ...


_ADAPTER_BY_EXCHANGE: dict[str, _AuthenticatedAdapterFactory] = {
    "gateio": GateioAdapter,
    "binance": BinanceAdapter,
    "okx": OkxAdapter,
    "bybit": BybitAdapter,
}

SUPPORTED_LIVE_EXCHANGES = frozenset(_ADAPTER_BY_EXCHANGE)
"""可以开实盘账户的交易所。API 层用它做校验,避免建出一个永远构造不出
适配器的账户——那种账户要到第一次下单时才暴露问题。"""


def build_authenticated_adapter(
    row: AccountRow, credentials: ExchangeCredentialRow
) -> LiveExchangeAdapter:
    """调用方必须自行确认 `row.mode is AccountMode.LIVE`(因此
    `row.exchange` 非空)——这里不重复做这个校验,`app.api.paper.
    authorize_account` 之后的 `_authorize_live_account`(或未来
    `live_engine.py` 里的等价校验)是这条断言真正被保证成立的地方。
    """
    assert row.exchange is not None
    adapter_cls = _ADAPTER_BY_EXCHANGE[row.exchange]
    settings = get_settings()
    # passphrase 只有 OKX 这类需要第三要素的交易所才有值;为 None 时
    # `_apply_credentials` 不写入,不需要在这里按交易所分支。
    encrypted_passphrase = credentials.api_passphrase_encrypted
    return adapter_cls.authenticated(
        api_key=decrypt_secret(credentials.api_key_encrypted, settings),
        api_secret=decrypt_secret(credentials.api_secret_encrypted, settings),
        testnet=credentials.is_testnet,
        passphrase=(
            None
            if encrypted_passphrase is None
            else decrypt_secret(encrypted_passphrase, settings)
        ),
    )
