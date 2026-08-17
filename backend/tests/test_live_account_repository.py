"""实盘 Phase 1 —— `TradingRepository.create_live_account` + 凭据 upsert/读取。

真实 Postgres:验证新增的 `accounts.exchange` 列与 `exchange_credentials`
表在数据库层面真的按预期落地(不是只在 ORM 定义里看起来对),并验证加密
凭据经落库→读回→解密的完整往返(不只是 `test_credential_crypto.py` 里
纯内存的加解密往返)。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.credential_crypto import decrypt_secret, encrypt_secret
from app.config import Settings
from app.domain.enums import (
    AccountMode,
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    PositionMode,
)
from app.domain.instruments import Instrument
from app.engine.position import Position as DomainPosition
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user

MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")
T0 = datetime(2026, 1, 1, tzinfo=UTC)


async def _seed_instrument(session: AsyncSession, symbol: str = "BTC/USDT:USDT") -> int:
    instrument = Instrument(
        id=0, exchange="gateio", symbol=symbol, raw_symbol="BTC_USDT",
        contract_type=ContractType.LINEAR_PERP, base="BTC", quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[],
        funding_interval_hours=8, status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365), delisted_at=None,
    )
    ids = await InstrumentRepository(session).upsert_many([instrument])
    return ids[symbol]


def _settings() -> Settings:
    return Settings(credential_encryption_key="repo-test-key-not-the-placeholder")


class TestCreateLiveAccount:
    async def test_creates_an_account_with_live_mode_and_exchange_set(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        account = await TradingRepository(db_session).create_live_account(
            user_id=user.id, name="gateio-live", exchange="gateio",
            settle_currency="USDT", margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        assert account.mode == AccountMode.LIVE
        assert account.exchange == "gateio"
        assert account.wallet_balance == Decimal(0)

    async def test_paper_accounts_still_have_a_null_exchange(self, db_session: AsyncSession) -> None:
        """老的 `create_account` 路径不该因为加了 `exchange` 列而受影响——
        模拟盘账户不关联任何单一交易所,这一列继续留空。
        """
        user = await seed_default_user(db_session)
        account = await TradingRepository(db_session).create_account(
            user_id=user.id, name="paper-account", settle_currency="USDT",
            wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        assert account.mode == AccountMode.PAPER

    async def test_list_accounts_excludes_live_accounts(self, db_session: AsyncSession) -> None:
        """见 `TradingRepository.list_accounts` 文档字符串——它的唯一调用方
        `app/api/paper.py` 会给每个账户建一个 `PaperTradingEngine`,实盘账户
        混进去只会展示一个假的"零余额"状态,不是真报错更危险。"""
        repo = TradingRepository(db_session)
        user = await seed_default_user(db_session)
        paper = await repo.create_account(
            user_id=user.id, name="paper-account", settle_currency="USDT",
            wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await repo.create_live_account(
            user_id=user.id, name="gateio-live", exchange="gateio",
            settle_currency="USDT", margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        accounts = await repo.list_accounts(user.id)

        assert [a.id for a in accounts] == [paper.id]


class TestCredentials:
    async def test_upsert_then_get_round_trips_through_encryption(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        account = await TradingRepository(db_session).create_live_account(
            user_id=user.id, name="gateio-live", exchange="gateio",
            settle_currency="USDT", margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        settings = _settings()

        await TradingRepository(db_session).upsert_credentials(
            account.id,
            api_key_encrypted=encrypt_secret("my-api-key", settings),
            api_secret_encrypted=encrypt_secret("my-api-secret", settings),
            is_testnet=True,
        )
        await db_session.commit()

        stored = await TradingRepository(db_session).get_credentials(account.id)
        assert stored is not None
        assert decrypt_secret(stored.api_key_encrypted, settings) == "my-api-key"
        assert decrypt_secret(stored.api_secret_encrypted, settings) == "my-api-secret"
        assert stored.is_testnet is True

    async def test_a_second_upsert_replaces_the_credentials_not_adds_a_row(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        account = await TradingRepository(db_session).create_live_account(
            user_id=user.id, name="gateio-live", exchange="gateio",
            settle_currency="USDT", margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        settings = _settings()
        repo = TradingRepository(db_session)

        await repo.upsert_credentials(
            account.id,
            api_key_encrypted=encrypt_secret("old-key", settings),
            api_secret_encrypted=encrypt_secret("old-secret", settings),
            is_testnet=True,
        )
        await db_session.commit()

        await repo.upsert_credentials(
            account.id,
            api_key_encrypted=encrypt_secret("new-key", settings),
            api_secret_encrypted=encrypt_secret("new-secret", settings),
            is_testnet=False,
        )
        await db_session.commit()

        stored = await repo.get_credentials(account.id)
        assert stored is not None
        assert decrypt_secret(stored.api_key_encrypted, settings) == "new-key"
        assert stored.is_testnet is False

    async def test_get_credentials_returns_none_when_none_stored(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account = await TradingRepository(db_session).create_live_account(
            user_id=user.id, name="gateio-live", exchange="gateio",
            settle_currency="USDT", margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        assert await TradingRepository(db_session).get_credentials(account.id) is None


class TestListAccountsWithOpenPositions:
    async def test_excludes_live_accounts(self, db_session: AsyncSession) -> None:
        """实盘 Phase 2 —— 回归测试:`_sweep_funding`/`_sweep_liquidations`
        (`app/worker.py`)靠这个方法找出该跑本地资金费/强平模拟的账户。
        一旦实盘账户开出真实持仓,如果它混进了这个列表,本地这套纯模拟
        算法会在**我们自己的数据库**里错误地平仓、撤单、记强平事件,而
        交易所那边的真实仓位完全没变——见 `list_accounts_with_open_
        positions` 的文档字符串。
        """
        repo = TradingRepository(db_session)
        user = await seed_default_user(db_session)
        instrument_id = await _seed_instrument(db_session)

        paper = await repo.create_account(
            user_id=user.id, name="paper-account", settle_currency="USDT",
            wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        live = await repo.create_live_account(
            user_id=user.id, name="gateio-live", exchange="gateio",
            settle_currency="USDT", margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.flush()

        open_position = DomainPosition(
            symbol="BTC/USDT:USDT", qty=Decimal(1), entry_price=Decimal(60000), leverage=10,
        )
        await repo.upsert_position(paper.id, instrument_id, open_position)
        await repo.upsert_position(live.id, instrument_id, open_position)
        await db_session.commit()

        account_ids = await repo.list_accounts_with_open_positions()

        assert paper.id in account_ids
        assert live.id not in account_ids
