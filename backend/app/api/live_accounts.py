"""实盘账户 REST API(实盘 Phase 1)。

只有两类操作:建账户(存加密凭据)、测试连接(只读 `fetch_balance`)。
**不下单**——那是 Phase 2 的范围,这里刻意不引入任何会改变交易所账户
状态的调用。
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import ccxt
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.paper import _live_exchange_error_to_http, authorize_account
from app.auth.credential_crypto import CredentialDecryptionError, encrypt_secret
from app.auth.dependencies import build_current_user_dependency
from app.config import get_settings
from app.db import get_session
from app.domain.enums import AccountMode
from app.models.account import Account as AccountRow
from app.models.account import ExchangeCredential as ExchangeCredentialRow
from app.models.user import User
from app.repositories.trading import TradingRepository
from app.schemas.live_account import LiveAccountCreate, LiveAccountOut, TestConnectionOut
from app.services.liquidation_fee import effective_liquidation_fee_rate
from app.services.live_adapter_factory import build_authenticated_adapter
from app.services.live_engine import _wrap_exchange_error

router = APIRouter(prefix="/api/live-accounts", tags=["live-accounts"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


def _to_live_account_out(row: AccountRow, *, is_testnet: bool) -> LiveAccountOut:
    assert row.exchange is not None  # create_live_account 恒填写此列
    return LiveAccountOut(
        id=row.id,
        name=row.name,
        exchange=row.exchange,
        settle_currency=row.settle_currency,
        margin_mode=row.margin_mode,
        position_mode=row.position_mode,
        wallet_balance=row.wallet_balance,
        maker_fee=row.maker_fee,
        taker_fee=row.taker_fee,
        # **报告实际生效的那个值,不是列里存的。** 实盘账户的预留费率按交易所
        # 推导(见 `services/liquidation_fee.py`),列里仍是 0——如果这里照实
        # 回 0,一个叫 `liquidation_fee_rate` 的字段就会和系统真正在用的费率
        # 对不上,而强平价正是按后者算的。同一个数在同一个界面上出现两种值,
        # 这个项目栽过一次了(盈亏归因面板的手续费符号)。
        liquidation_fee_rate=effective_liquidation_fee_rate(row),
        is_testnet=is_testnet,
    )


async def _authorize_live_account(
    account_id: int, session: AsyncSession, user_id: int
) -> tuple[AccountRow, ExchangeCredentialRow]:
    """比 `authorize_account` 多两步:确认这是一个 LIVE 账户,且凭据确实
    存在——两者都不该发生但理论上可能(比如凭据在建账户后被单独删除),
    统一在这里堵住,调用方不用各自重复判断。
    """
    row = await authorize_account(account_id, session, user_id)
    if row.mode is not AccountMode.LIVE:
        raise HTTPException(status_code=422, detail=f"账户 {account_id} 不是实盘账户")
    credentials = await TradingRepository(session).get_credentials(account_id)
    if credentials is None:
        raise HTTPException(status_code=404, detail=f"账户 {account_id} 还没有配置交易所凭据")
    return row, credentials


@router.post("", response_model=LiveAccountOut, status_code=201)
async def create_live_account(
    body: LiveAccountCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> LiveAccountOut:
    repo = TradingRepository(session)
    row = await repo.create_live_account(
        user_id=user.id,
        name=body.name,
        exchange=body.exchange,
        settle_currency=body.settle_currency,
        margin_mode=body.margin_mode,
        position_mode=body.position_mode,
        maker_fee=body.fee_config.maker_fee,
        taker_fee=body.fee_config.taker_fee,
        liquidation_fee_rate=body.fee_config.liquidation_fee_rate,
    )
    settings = get_settings()
    await repo.upsert_credentials(
        row.id,
        api_key_encrypted=encrypt_secret(body.api_key, settings),
        api_secret_encrypted=encrypt_secret(body.api_secret, settings),
        api_passphrase_encrypted=(
            None if body.api_passphrase is None else encrypt_secret(body.api_passphrase, settings)
        ),
        is_testnet=body.is_testnet,
    )
    await session.commit()
    return _to_live_account_out(row, is_testnet=body.is_testnet)


@router.get("", response_model=list[LiveAccountOut])
async def list_live_accounts(
    session: AsyncSession = Depends(_session), user: User = Depends(_current_user)
) -> list[LiveAccountOut]:
    repo = TradingRepository(session)
    rows = await repo.list_live_accounts(user.id)
    out = []
    for row in rows:
        credentials = await repo.get_credentials(row.id)
        # 正常不会发生(凭据总是与账户一起建),缺失时保守报 testnet=True——
        # 宁可让调用方以为这是测试网账户而少做点什么,也不要在凭据缺失
        # 这种异常状态下暗示"这是主网"。
        out.append(_to_live_account_out(row, is_testnet=credentials.is_testnet if credentials else True))
    return out


@router.post("/{account_id}/test-connection", response_model=TestConnectionOut)
async def test_connection(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> TestConnectionOut:
    row, credentials = await _authorize_live_account(account_id, session, user.id)
    try:
        adapter = build_authenticated_adapter(row, credentials)
    except CredentialDecryptionError as exc:
        # 不接住的话 FastAPI 会返回一个没有 body 的通用 500,用户点了"测试
        # 连接"只看到"失败"两个字——而这恰恰是最需要把原因说清楚的时刻:
        # 密钥换过了,所有实盘账户都得重新录入凭据,不是这一家交易所的问题。
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    try:
        balance = await adapter.fetch_balance()
    except ccxt.BaseError as exc:
        raise _live_exchange_error_to_http(_wrap_exchange_error(exc)) from exc
    finally:
        await adapter.close()

    # 实盘 Phase 4:成功的连接测试同时也是"这把凭据健康"的一次确认——
    # `app/worker.py::_run_auto_trading` 的 tick 前置检查要用这个时间戳。
    await TradingRepository(session).mark_credentials_verified(account_id, ts=datetime.now(UTC))
    await session.commit()

    return TestConnectionOut(
        ok=True, currency=balance.currency, total=balance.total, free=balance.free, used=balance.used
    )
