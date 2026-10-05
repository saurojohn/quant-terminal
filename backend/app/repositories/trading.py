"""模拟盘账户/持仓/订单/成交/资金费/强平的读写(Task 23)。

DB 行按 `(account_id, instrument_id)` 组织(外键关系),内核按 `symbol`
工作(`app.engine.account.Account.positions: Mapping[str, Position]`)——
这层仓储就是两套坐标系之间的翻译,调用方(`PaperTradingEngine`)只应该
看到 `symbol`,不该自己拼 `instrument_id`。

`app.models.account.Position`(DB 行)与 `app.engine.position.Position`
(领域对象)同名,这里全部把 DB 行起别名为 `*Row` 消歧——与
`app/api/market.py` 处理 `Instrument` 撞名的方式一致。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import (
    AccountMode,
    MarginMode,
    OrderSide,
    OrderSource,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
)
from app.engine.account import Account as DomainAccount
from app.engine.funding import FundingPayment
from app.engine.liquidation import LiquidationEvent
from app.engine.orders import Order as DomainOrder
from app.engine.position import Position as DomainPosition
from app.exchanges.base import ExchangeFill
from app.models.account import Account as AccountRow
from app.models.account import AccountEquitySnapshot as AccountEquitySnapshotRow
from app.models.account import ExchangeCredential as ExchangeCredentialRow
from app.models.account import Fill as FillRow
from app.models.account import FundingPayment as FundingPaymentRow
from app.models.account import LeverageChange as LeverageChangeRow
from app.models.account import LiquidationEvent as LiquidationEventRow
from app.models.account import Order as OrderRow
from app.models.account import Position as PositionRow
from app.models.auto_trade import AutoTradeConfig as AutoTradeConfigRow

_OPEN_LIVE_ORDER_STATUSES = (
    OrderStatus.NEW,
    OrderStatus.PARTIALLY_FILLED,
    OrderStatus.SUBMITTING,
    OrderStatus.SUBMISSION_UNKNOWN,
)
"""实盘订单(Phase 3)里还没有定论、需要对账 cron 持续核对的状态集合。
`FILLED`/`CANCELED`/`REJECTED`/`EXPIRED` 是终态,交易所不会再更新它们,
不需要反复查。"""

_CANCELLABLE_STATUSES = (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
"""可以安全撤掉的状态。**比 `_OPEN_LIVE_ORDER_STATUSES` 窄两个,窄掉的
那两个都不能撤:**

- `SUBMITTING`:提交发出去了但还没拿到回执,这笔单在交易所那边到底存不存在
  是未知的——拿一个可能不存在的 id 去撤单只会得到一个错误,而真正的风险是
  它其实已经成立了、撤单又失败,于是我们以为撤掉了。
- `SUBMISSION_UNKNOWN`:整个下单状态机里唯一一个刻意"停在这里等人"的状态。
  系统对它不猜、不重试、不撤单,这条规矩不能因为多了个挂单调仓就破例。
"""

_TERMINAL_ORDER_STATUSES = frozenset(
    {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}
)
_ORDER_STATUS_RANK = {
    OrderStatus.SUBMITTING: 0,
    OrderStatus.SUBMISSION_UNKNOWN: 0,
    OrderStatus.NEW: 1,
    OrderStatus.PARTIALLY_FILLED: 2,
    **{status: 3 for status in _TERMINAL_ORDER_STATUSES},
}


def order_status_may_advance(current: OrderStatus, new: OrderStatus) -> bool:
    """订单状态只许前进,不许被迟到/乱序的写入拉回去。

    同一行订单会被好几条路径写:提交返回、WebSocket 推送、对账 cron、撤单。
    它们之间没有顺序保证——限价单刚提交就成交时,监听先写了 FILLED,随后
    `place_order` 才用提交响应里的 NEW 覆盖回去;撤单请求发出时订单已经
    部分成交,撤单路径又会无条件写 CANCELED 盖掉成交状态。本地因此卡在一个
    过时的状态上,直到下一轮对账才被纠正,期间它会出现在挂单列表里、被自动
    调仓拿去撤单。

    规则:终态不再改变;非终态只能前进(NEW → PARTIALLY_FILLED → 终态)。
    `SUBMITTING`/`SUBMISSION_UNKNOWN` 排在最前,所以"提交结果不确定"的订单
    仍然可以被监听/对账改判成交易所给出的真实状态。
    """
    if new == current:
        return True
    if current in _TERMINAL_ORDER_STATUSES:
        return False
    return _ORDER_STATUS_RANK[new] >= _ORDER_STATUS_RANK[current]


@dataclass(frozen=True)
class PendingOrder:
    """一张挂单及其数据库主键与所属合约——引擎撮合时既要领域对象
    (喂给 `match_order_at_price`),又要 id/instrument_id(用来回写状态)。
    """

    id: int
    instrument_id: int
    order: DomainOrder


class TradingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------------
    # 账户
    # ------------------------------------------------------------------

    async def create_account(
        self,
        *,
        user_id: int,
        name: str,
        settle_currency: str,
        wallet_balance: Decimal,
        margin_mode: MarginMode,
        position_mode: PositionMode,
        maker_fee: Decimal,
        taker_fee: Decimal,
        liquidation_fee_rate: Decimal = Decimal(0),
        spread_bps: Decimal | None = None,
        fill_requires_trade_through: bool = False,
    ) -> AccountRow:
        account = AccountRow(
            user_id=user_id,
            mode=AccountMode.PAPER,
            name=name,
            settle_currency=settle_currency,
            wallet_balance=wallet_balance,
            margin_mode=margin_mode,
            position_mode=position_mode,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            liquidation_fee_rate=liquidation_fee_rate,
            spread_bps=spread_bps,
            fill_requires_trade_through=fill_requires_trade_through,
        )
        self.session.add(account)
        await self.session.flush()
        return account

    async def create_live_account(
        self,
        *,
        user_id: int,
        name: str,
        exchange: str,
        settle_currency: str,
        margin_mode: MarginMode,
        position_mode: PositionMode,
        maker_fee: Decimal,
        taker_fee: Decimal,
        liquidation_fee_rate: Decimal = Decimal(0),
        spread_bps: Decimal | None = None,
        fill_requires_trade_through: bool = False,
    ) -> AccountRow:
        """`wallet_balance` 落 0,不是留空——真实余额只有交易所自己知道,
        这一步(Phase 1)还没有对账逻辑去回填它(那是 Phase 3 的
        `sweep_live_reconciliation`),在那之前这一列本来就不代表任何真实
        数字,标 0 比标一个用户随手填的、马上就会跟真实余额对不上的数字
        更诚实。
        """
        account = AccountRow(
            user_id=user_id,
            mode=AccountMode.LIVE,
            exchange=exchange,
            name=name,
            settle_currency=settle_currency,
            wallet_balance=Decimal(0),
            margin_mode=margin_mode,
            position_mode=position_mode,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            liquidation_fee_rate=liquidation_fee_rate,
            spread_bps=spread_bps,
            fill_requires_trade_through=fill_requires_trade_through,
        )
        self.session.add(account)
        await self.session.flush()
        return account

    async def get_account_row(self, account_id: int) -> AccountRow | None:
        return await self.session.get(AccountRow, account_id)

    async def list_live_accounts(self, user_id: int) -> list[AccountRow]:
        """`list_accounts` 的镜像——那个方法刻意排除 `LIVE`(见其文档字符串),
        这里反过来只要 `LIVE`,供 `app/api/live_accounts.py` 单独展示。"""
        result = await self.session.execute(
            select(AccountRow)
            .where(AccountRow.user_id == user_id, AccountRow.mode == AccountMode.LIVE)
            .order_by(AccountRow.id.desc())
        )
        return list(result.scalars())

    async def list_accounts(self, user_id: int) -> list[AccountRow]:
        """前端(Task 25)刷新页面后要能找回之前建过的账户——没有这个查询,
        每次刷新都只能新建一个,账户会无限堆积。

        **排除 `AccountMode.LIVE`。** 这个方法唯一的调用方是
        `app/api/paper.py::list_accounts`,它对每个账户都用
        `PaperTradingEngine.create()` 建一个引擎、靠本地 Order/Fill 推算
        权益——实盘账户的真实状态在交易所那边,不是这套推算逻辑管得到的
        (`LiveTradingEngine` 是 Phase 2 的范围)。混进来不会报错(新建的
        实盘账户 Order/Fill 都是空的),但会把"钱包余额 0、无持仓"这个
        纯粹因为没接上真实引擎而产生的假象,当成这个账户的真实状态展示
        给用户——这是比报错更危险的静默错误。
        """
        # 按自增主键倒序,不用 `created_at`——同一事务里连续插入的两行时间戳
        # 可能精度相同而相等,主键是唯一能保证"先后顺序"的单调依据。
        result = await self.session.execute(
            select(AccountRow)
            .where(AccountRow.user_id == user_id, AccountRow.mode != AccountMode.LIVE)
            .order_by(AccountRow.id.desc())
        )
        return list(result.scalars())

    async def set_wallet_balance(self, account_id: int, wallet_balance: Decimal) -> None:
        row = await self.session.get(AccountRow, account_id)
        if row is not None:
            row.wallet_balance = wallet_balance

    # ------------------------------------------------------------------
    # account_equity_snapshots —— 权益时序(回撤熔断的地基)
    # ------------------------------------------------------------------

    async def record_equity_snapshot(
        self,
        account_id: int,
        *,
        ts: datetime,
        equity: Decimal,
        wallet_balance: Decimal,
        margin_ratio: Decimal | None,
    ) -> None:
        """记一次权益采样。**同一账户同一时刻重复写入静默忽略。**

        采样点由调用方对齐到整分钟(见 `align_sample_ts`),所以调仓 tick 与
        定时采样撞在同一分钟是常态而不是异常——靠 `(account_id, ts)` 唯一约束
        幂等吸收,与 `record_funding_payment` 同一个"幂等靠数据库主键、不靠
        应用层判重"的既有做法。

        用 `DO NOTHING` 而不是 `DO UPDATE`:两次采样落在同一分钟时,先写的
        那条并不比后写的更差(都是那一分钟的真实权益),没有理由为了一个
        无关紧要的差别多做一次写。
        """
        stmt = (
            pg_insert(AccountEquitySnapshotRow)
            .values(
                account_id=account_id,
                ts=ts,
                equity=equity,
                wallet_balance=wallet_balance,
                margin_ratio=margin_ratio,
            )
            .on_conflict_do_nothing(index_elements=["account_id", "ts"])
        )
        await self.session.execute(stmt)

    async def list_equity_snapshots(
        self, account_id: int, *, since: datetime | None = None, limit: int = 5000
    ) -> list[AccountEquitySnapshotRow]:
        """按时间升序返回权益采样。

        升序而不是倒序:调用方要么画曲线、要么算回撤,两者都从最早的一端
        开始读——倒序取回来还得再翻一次。
        """
        stmt = select(AccountEquitySnapshotRow).where(
            AccountEquitySnapshotRow.account_id == account_id
        )
        if since is not None:
            stmt = stmt.where(AccountEquitySnapshotRow.ts >= since)
        result = await self.session.execute(
            stmt.order_by(AccountEquitySnapshotRow.ts).limit(limit)
        )
        return list(result.scalars())

    async def list_recent_equity_snapshots(
        self, account_id: int, *, since: datetime, limit: int = 5000
    ) -> list[AccountEquitySnapshotRow]:
        """窗口内**最新**的 `limit` 条权益采样,仍按时间升序返回。

        与 `list_equity_snapshots` 的区别在于超出 `limit` 时丢哪一端:那个方法
        升序取前 N 条,丢掉的是最新的——对"当前权益取最后一条"的熔断判定是
        致命的(采样每 5 分钟一条,约 17 天后就会读到陈旧权益)。这里取最新
        的 N 条,再翻回升序。
        """
        result = await self.session.execute(
            select(AccountEquitySnapshotRow)
            .where(
                AccountEquitySnapshotRow.account_id == account_id,
                AccountEquitySnapshotRow.ts >= since,
            )
            .order_by(AccountEquitySnapshotRow.ts.desc())
            .limit(limit)
        )
        return list(reversed(list(result.scalars())))

    async def max_equity_since(self, account_id: int, since: datetime) -> Decimal | None:
        """窗口内的最高权益,没有采样时为 `None`。回撤的峰值用它,不必把整个
        窗口的采样都取回来。"""
        result = await self.session.execute(
            select(func.max(AccountEquitySnapshotRow.equity)).where(
                AccountEquitySnapshotRow.account_id == account_id,
                AccountEquitySnapshotRow.ts >= since,
            )
        )
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # exchange_credentials —— 实盘账户的加密凭据,1:1(见 ExchangeCredential)
    # ------------------------------------------------------------------

    async def upsert_credentials(
        self,
        account_id: int,
        *,
        api_key_encrypted: str,
        api_secret_encrypted: str,
        is_testnet: bool,
        api_passphrase_encrypted: str | None = None,
    ) -> ExchangeCredentialRow:
        """建凭据或换凭据(用户重新生成了 API Key)用同一个方法——与
        `AutoTradeRepository.upsert_config` 同一个"1:1 详情表用 UPSERT"理由。
        """
        insert_stmt = pg_insert(ExchangeCredentialRow).values(
            account_id=account_id,
            api_key_encrypted=api_key_encrypted,
            api_secret_encrypted=api_secret_encrypted,
            api_passphrase_encrypted=api_passphrase_encrypted,
            is_testnet=is_testnet,
        )
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=["account_id"],
            set_={
                "api_key_encrypted": insert_stmt.excluded.api_key_encrypted,
                "api_secret_encrypted": insert_stmt.excluded.api_secret_encrypted,
                # 换凭据时 passphrase 一并覆盖(含覆盖成 NULL)——从 OKX 换到
                # 别家时留着旧 passphrase 会是一条无人知晓的僵尸数据。
                "api_passphrase_encrypted": insert_stmt.excluded.api_passphrase_encrypted,
                "is_testnet": insert_stmt.excluded.is_testnet,
            },
        ).returning(ExchangeCredentialRow)
        result = await self.session.execute(upsert_stmt)
        return result.scalar_one()

    async def get_credentials(self, account_id: int) -> ExchangeCredentialRow | None:
        return await self.session.get(ExchangeCredentialRow, account_id)

    async def mark_credentials_verified(self, account_id: int, *, ts: datetime) -> None:
        """记一次"这把凭据在 `ts` 时刻确认能正常连上交易所"(实盘 Phase 4)。
        两个调用方:`POST /api/live-accounts/{id}/test-connection` 成功时
        (用户主动确认),`app/worker.py::_sweep_live_reconciliation` 每轮
        对账成功时(系统自动探测)——`_run_auto_trading` 的 tick 前置检查
        据此判断"这个实盘账户的交易所连接最近还健康吗"。找不到这一行
        (凭据被删了)静默跳过,不是这个方法该报错的场景。
        """
        row = await self.session.get(ExchangeCredentialRow, account_id)
        if row is not None:
            row.last_verified_at = ts

    # ------------------------------------------------------------------
    # 持仓:领域 Account 的重建与持久化
    # ------------------------------------------------------------------

    async def load_position_rows(self, account_id: int) -> list[PositionRow]:
        """这个账户的全部持仓行。

        **单独开出来是为了让调用方先拿行、再从行里取 `instrument_id`。**
        此前 `PaperTradingEngine.create` 要先发一次
        `list_position_instrument_ids` 只为知道涉及哪些合约,再发
        `load_domain_account` 把同一批行**再查一遍**——挂单那边同理。
        单账户建一次引擎因此要 6 条 SQL,而模拟盘面板每分钟要建三十多次。
        """
        result = await self.session.execute(
            select(PositionRow).where(PositionRow.account_id == account_id)
        )
        return list(result.scalars())

    def domain_account_from_rows(
        self,
        account_row: AccountRow,
        position_rows: Sequence[PositionRow],
        symbol_by_instrument_id: Mapping[int, str],
    ) -> DomainAccount:
        """把已经取回来的持仓行拼成领域账户。纯映射,不碰数据库。"""
        positions: dict[str, DomainPosition] = {}
        for row in position_rows:
            symbol = symbol_by_instrument_id.get(row.instrument_id)
            if symbol is None:
                continue  # 合约元数据被删了——与 `create` 里的同一条兜底
            positions[symbol] = DomainPosition(
                symbol=symbol,
                qty=row.qty,
                entry_price=row.entry_price,
                leverage=row.leverage,
                isolated_margin=row.isolated_margin or Decimal(0),
                realized_pnl=row.realized_pnl,
                cum_funding=row.cum_funding,
            )
        return DomainAccount(
            wallet_balance=account_row.wallet_balance,
            margin_mode=account_row.margin_mode,
            position_mode=account_row.position_mode,
            positions=positions,
        )

    async def load_domain_account(
        self, account_row: AccountRow, symbol_by_instrument_id: Mapping[int, str]
    ) -> DomainAccount:
        """按 `account_row` 已知的钱包余额与模式,拼出全部持仓,组装成
        `app.engine.account.Account`——重启恢复的核心就是这个方法。

        `symbol_by_instrument_id` 由调用方传入而不是这里现查:调用方
        (`PaperTradingEngine`)本来就要为每个持仓解析 `InstrumentSpec`,
        避免同一批 instrument 被查两次。
        """
        result = await self.session.execute(
            select(PositionRow).where(PositionRow.account_id == account_row.id)
        )
        positions: dict[str, DomainPosition] = {}
        for row in result.scalars():
            symbol = symbol_by_instrument_id[row.instrument_id]
            positions[symbol] = DomainPosition(
                symbol=symbol,
                qty=row.qty,
                entry_price=row.entry_price,
                leverage=row.leverage,
                isolated_margin=row.isolated_margin or Decimal(0),
                realized_pnl=row.realized_pnl,
                cum_funding=row.cum_funding,
            )
        return DomainAccount(
            wallet_balance=account_row.wallet_balance,
            margin_mode=account_row.margin_mode,
            position_mode=account_row.position_mode,
            positions=positions,
        )

    async def list_position_instrument_ids(self, account_id: int) -> list[int]:
        """这个账户当前持仓涉及哪些合约——重启恢复时用它决定要为哪些
        `instrument_id` 解析 `symbol`/`InstrumentSpec`,不必加载全市场合约。
        """
        result = await self.session.execute(
            select(PositionRow.instrument_id).where(PositionRow.account_id == account_id)
        )
        return list(result.scalars())

    async def list_held_instrument_ids_for_accounts(
        self, account_ids: Sequence[int]
    ) -> frozenset[int]:
        """`list_position_instrument_ids`/`list_pending_order_instrument_ids`
        的多账户合并版——`GET /api/paper/accounts`(`app/api/paper.py::
        list_accounts`)要给用户名下每个账户各建一次 `PaperTradingEngine`,
        每次 `create()` 都会为该账户持有的合约单独查一遍
        `InstrumentRepository.get_by_ids()`(fix #7 已把单账户内部从 2N 条
        查询降到 O(1),但跨账户仍是"每账户各查一次")。这里一次性取回全部
        账户涉及的 `instrument_id` 并集,调用方据此只对 `InstrumentRepository`
        发一次批量查询,结果作为共享缓存传给每个账户的 `create()` 调用——
        用户名下多个账户如果持有同一个合约(常见情形),重复查询就完全
        省掉了。两条查询(持仓 + 挂单)而不是每账户各两条。
        """
        if not account_ids:
            return frozenset()
        ids = list(account_ids)
        position_result = await self.session.execute(
            select(PositionRow.instrument_id).where(PositionRow.account_id.in_(ids))
        )
        order_result = await self.session.execute(
            select(OrderRow.instrument_id).where(
                OrderRow.account_id.in_(ids), OrderRow.status == OrderStatus.NEW
            )
        )
        return frozenset(position_result.scalars()) | frozenset(order_result.scalars())

    async def upsert_position(
        self, account_id: int, instrument_id: int, position: DomainPosition
    ) -> None:
        """持仓归零时删除整行,而不是留一条 `qty=0` 的记录——`positions`
        表的存在本身就该等价于"有仓位",查询时不必额外过滤 `qty != 0`。
        """
        existing = await self.session.get(PositionRow, (account_id, instrument_id))
        if position.is_flat:
            if existing is not None:
                await self.session.delete(existing)
            return

        side = PositionSide.LONG if position.qty >= 0 else PositionSide.SHORT
        if existing is None:
            self.session.add(
                PositionRow(
                    account_id=account_id,
                    instrument_id=instrument_id,
                    side=side,
                    qty=position.qty,
                    entry_price=position.entry_price,
                    leverage=position.leverage,
                    isolated_margin=position.isolated_margin,
                    realized_pnl=position.realized_pnl,
                    cum_funding=position.cum_funding,
                )
            )
        else:
            existing.side = side
            existing.qty = position.qty
            existing.entry_price = position.entry_price
            existing.leverage = position.leverage
            existing.isolated_margin = position.isolated_margin
            existing.realized_pnl = position.realized_pnl
            existing.cum_funding = position.cum_funding

    # ------------------------------------------------------------------
    # 挂单
    # ------------------------------------------------------------------

    async def list_pending_order_instrument_ids(self, account_id: int) -> list[int]:
        """挂单涉及哪些合约——用法与 `list_position_instrument_ids` 相同:
        重启恢复时按需解析 `symbol`,不加载全市场合约。
        """
        result = await self.session.execute(
            select(OrderRow.instrument_id)
            .where(OrderRow.account_id == account_id, OrderRow.status == OrderStatus.NEW)
            .distinct()
        )
        return list(result.scalars())

    async def load_pending_order_rows(self, account_id: int) -> list[OrderRow]:
        """状态为 `NEW` 的挂单行。理由同 `load_position_rows`。"""
        result = await self.session.execute(
            select(OrderRow).where(
                OrderRow.account_id == account_id, OrderRow.status == OrderStatus.NEW
            )
        )
        return list(result.scalars())

    def pending_orders_from_rows(
        self, order_rows: Sequence[OrderRow], symbol_by_instrument_id: Mapping[int, str]
    ) -> list[PendingOrder]:
        """把已经取回来的挂单行映射成领域对象。纯映射,不碰数据库。"""
        return [
            PendingOrder(
                id=row.id,
                instrument_id=row.instrument_id,
                order=_order_row_to_domain(row, symbol_by_instrument_id),
            )
            for row in order_rows
            if row.instrument_id in symbol_by_instrument_id
        ]

    async def load_pending_orders(
        self, account_id: int, symbol_by_instrument_id: Mapping[int, str]
    ) -> list[PendingOrder]:
        """状态为 `NEW` 的挂单——本模型没有盘口深度,不存在部分成交
        (`app/engine/matching.py` 模块文档已说明),所以"挂着"只有这一种状态。
        """
        result = await self.session.execute(
            select(OrderRow).where(OrderRow.account_id == account_id, OrderRow.status == OrderStatus.NEW)
        )
        return [
            PendingOrder(
                id=row.id,
                instrument_id=row.instrument_id,
                order=_order_row_to_domain(row, symbol_by_instrument_id),
            )
            for row in result.scalars()
        ]

    async def create_order(
        self,
        *,
        account_id: int,
        instrument_id: int,
        order: DomainOrder,
        status: OrderStatus,
        created_at_bar: datetime,
        source: OrderSource = OrderSource.MANUAL,
    ) -> int:
        row = OrderRow(
            account_id=account_id,
            instrument_id=instrument_id,
            side=order.side,
            type=order.order_type,
            qty=order.qty,
            price=order.price,
            stop_price=order.stop_price,
            reduce_only=order.reduce_only,
            time_in_force=order.time_in_force,
            status=status,
            client_order_id=order.client_order_id or uuid4().hex,
            created_at_bar=created_at_bar,
            source=source,
        )
        self.session.add(row)
        await self.session.flush()
        return row.id

    async def get_order(self, order_id: int, account_id: int) -> OrderRow | None:
        """按主键直接查一行(而不是像 `cancel_order_by_id` 曾经做的那样
        `list_orders(limit=500)` 再线性扫描找 id)——`account_id` 校验放在
        这里而不是留给调用方,保证"查到的这一行确实属于这个账户"这个前提
        不会被漏掉:直接暴露的 `order_id` 是外部输入,不做归属校验就是让
        任意账户能查到/进而操作别的账户的订单行。"""
        row = await self.session.get(OrderRow, order_id)
        if row is None or row.account_id != account_id:
            return None
        return row

    async def update_order_status(self, order_id: int, status: OrderStatus) -> None:
        row = await self.session.get(OrderRow, order_id)
        if row is not None and order_status_may_advance(row.status, status):
            row.status = status

    async def set_order_exchange_ack(
        self, order_id: int, *, exchange_order_id: str, status: OrderStatus
    ) -> None:
        """实盘下单专属(Phase 2)——提交成功后一次性回填 `exchange_order_id`
        与最终状态。与 `update_order_status` 分开是因为多数调用点(模拟盘
        撮合、撤单)只有状态可更新,没有交易所订单 id 这个概念;共用一个
        方法会让"要不要传 exchange_order_id"变成模拟盘调用点也要操心的
        问题。
        """
        row = await self.session.get(OrderRow, order_id)
        if row is not None:
            row.exchange_order_id = exchange_order_id
            if order_status_may_advance(row.status, status):
                row.status = status

    async def list_orders(self, account_id: int, *, limit: int = 200) -> list[OrderRow]:
        result = await self.session.execute(
            select(OrderRow)
            .where(OrderRow.account_id == account_id)
            .order_by(OrderRow.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars())

    async def find_order_by_exchange_id(
        self, account_id: int, exchange_order_id: str
    ) -> OrderRow | None:
        """WebSocket 监听服务(实盘 Phase 3)收到一条订单状态更新时,拿交易所
        的 `exchange_order_id` 找回本地那一行——多数情况下这行已经在 Phase 2
        下单流程里被 `set_order_exchange_ack` 回填过。"""
        result = await self.session.execute(
            select(OrderRow).where(
                OrderRow.account_id == account_id, OrderRow.exchange_order_id == exchange_order_id
            )
        )
        return result.scalar_one_or_none()

    async def find_order_by_client_order_id(
        self, account_id: int, client_order_id: str
    ) -> OrderRow | None:
        """`find_order_by_exchange_id` 找不到时的兜底——覆盖
        `SUBMISSION_UNKNOWN` 这种本地从未成功回填过 `exchange_order_id`、
        但交易所那边其实已经受理了这笔提交的情形,这时只有
        `client_order_id`(提交前就已经写进本地行)能把两边对上号。
        """
        result = await self.session.execute(
            select(OrderRow).where(
                OrderRow.account_id == account_id, OrderRow.client_order_id == client_order_id
            )
        )
        return result.scalar_one_or_none()

    async def list_open_live_orders(self, account_id: int) -> list[OrderRow]:
        """本地状态还没有定论、需要对账 cron 核对的实盘订单(实盘 Phase 3)。
        见 `_OPEN_LIVE_ORDER_STATUSES` 的取舍说明。"""
        result = await self.session.execute(
            select(OrderRow).where(
                OrderRow.account_id == account_id, OrderRow.status.in_(_OPEN_LIVE_ORDER_STATUSES)
            )
        )
        return list(result.scalars())

    async def list_open_orders_from_source(
        self, account_id: int, source: OrderSource
    ) -> list[OrderRow]:
        """这个来源下、还挂着没有定论的订单。

        **挂单调仓每一轮都要先撤掉上一轮自己挂的单**——上一轮没成交的单还
        在盘口,不撤就会和这一轮的单同时在场,成交起来是双倍仓位。

        按来源过滤而不是"这个账户所有未完结的单":用户自己在界面上挂的
        限价单必须原样留着,撤掉它是在毁掉用户的意图。

        状态集合用 `_CANCELLABLE_STATUSES` 而不是 `_OPEN_LIVE_ORDER_STATUSES`
        ——`SUBMITTING`/`SUBMISSION_UNKNOWN` 都不能撤,理由见那个常量。
        """
        result = await self.session.execute(
            select(OrderRow).where(
                OrderRow.account_id == account_id,
                OrderRow.source == source,
                OrderRow.status.in_(_CANCELLABLE_STATUSES),
            )
        )
        return list(result.scalars())

    async def list_orders_needing_attention(self, account_id: int) -> list[OrderRow]:
        """提交结果不确定、**系统不会再自动处理**的订单行。

        `SUBMISSION_UNKNOWN` 是整个下单状态机里唯一一个刻意"停在这里不动"
        的状态:提交发出去了,响应没回来,连查询也失败——交易所那边到底
        有没有成立这笔单,只有人去后台看才知道。系统不猜、不重试、不撤单,
        因为每一种猜法都可能是"重复下了一笔真实资金的单"。

        但"不自动处理"不等于"不给人看"。在此之前这个状态只存在于日志和
        Prometheus 计数器里,用户在界面上完全看不到——一个必须由人接手的
        状态,却没有任何地方告诉人它发生了。这个方法就是补这个缺口。

        `SUBMITTING` 不在这里:它是正常的瞬时状态(提交中),几秒内就会
        转成别的。真正卡住的 `SUBMITTING` 由 `app/worker.py` 的
        `_SUBMITTING_GIVE_UP_AFTER` 兜底转成 `SUBMISSION_UNKNOWN`,到那时
        自然会出现在这个列表里。
        """
        result = await self.session.execute(
            select(OrderRow)
            .where(
                OrderRow.account_id == account_id,
                OrderRow.status == OrderStatus.SUBMISSION_UNKNOWN,
            )
            .order_by(OrderRow.created_at.desc())
        )
        return list(result.scalars())

    async def list_live_pending_order_rows(self, account_id: int) -> list[OrderRow]:
        """实盘账户当前真正挂在交易所的订单行(实盘 Phase 5)。

        **与 `list_open_live_orders` 的区别是"给谁看"。** 那个方法服务于
        对账 cron,范围刻意更宽:`SUBMITTING`(还没确认提交出去)和
        `SUBMISSION_UNKNOWN`(提交结果不确定)也算"需要核对"。但这两种状态
        的订单**不该出现在用户的挂单列表里**——它们在交易所那边是否存在
        都还没有定论,列出来会让人以为有一张可以撤销的挂单,而实际上
        `cancel_order` 找不到 `exchange_order_id` 会直接失败。

        因此这里只取已经确认在交易所挂着的:状态是 `NEW`/`PARTIALLY_FILLED`
        **且** `exchange_order_id` 已回填。

        返回 ORM 行而不是 `PendingOrder`——后者需要 symbol,而 symbol 要查
        合约表才知道。让调用方先拿到行、再按实际用到的 `instrument_id` 查
        一次元数据,比在这里为了拼一个字段就把整张合约表拉进来更省。
        """
        result = await self.session.execute(
            select(OrderRow)
            .where(
                OrderRow.account_id == account_id,
                OrderRow.status.in_((OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)),
                OrderRow.exchange_order_id.is_not(None),
            )
            .order_by(OrderRow.created_at.desc())
        )
        return list(result.scalars())

    @staticmethod
    def to_pending_order(row: OrderRow, symbol_by_instrument_id: Mapping[int, str]) -> PendingOrder:
        """`OrderRow` → `PendingOrder`。与 `list_live_pending_order_rows`
        配对使用,把"查行"和"补 symbol"两步拼起来。"""
        return PendingOrder(
            id=row.id,
            instrument_id=row.instrument_id,
            order=_order_row_to_domain(row, symbol_by_instrument_id),
        )

    async def list_live_accounts_with_credentials(self) -> list[AccountRow]:
        """全系统范围内、已经配置了交易所凭据的实盘账户(实盘 Phase 3)——
        不按 `user_id` 过滤,理由与 `list_accounts_with_open_positions` 相同:
        调用方(WebSocket 监听服务、`sweep_live_reconciliation` 对账 cron)
        是内部维护任务,理应覆盖全部用户。**内连接 `ExchangeCredentialRow`
        天然排除还没配凭据的实盘账户**——那种账户根本没法构造出认证适配器,
        订阅/对账无从谈起,不是"排除"而是"这类账户此刻确实没有可做的事"。
        """
        result = await self.session.execute(
            select(AccountRow)
            .join(ExchangeCredentialRow, ExchangeCredentialRow.account_id == AccountRow.id)
            .where(AccountRow.mode == AccountMode.LIVE)
        )
        return list(result.scalars())

    async def list_fills(
        self,
        account_id: int,
        *,
        limit: int = 200,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[tuple[FillRow, OrderRow]]:
        """`FillRow.account_id` 本身足够按账户过滤(见该列的文档字符串),
        但这里仍然 join `OrderRow`——调用方用它拿 `instrument_id`/`symbol`,
        不必再单独查一次订单。

        **`since`/`until` 不是可有可无的便利参数。** 在它们之前这个方法只有
        一个写死的 `limit=200`,而唯一的调用方(`GET /accounts/{id}/fills`)
        连这个参数都不暴露——想看上个月的成交、想核对某一天到底发生了什么,
        都做不到,只能拿到最近 200 笔。跑了几周的账户,那可能只覆盖两天。
        """
        stmt = (
            select(FillRow, OrderRow)
            .join(OrderRow, FillRow.order_id == OrderRow.id)
            .where(FillRow.account_id == account_id)
        )
        if since is not None:
            stmt = stmt.where(FillRow.ts >= since)
        if until is not None:
            stmt = stmt.where(FillRow.ts <= until)
        result = await self.session.execute(
            stmt.order_by(FillRow.ts.desc()).limit(limit)
        )
        return [(fill, order) for fill, order in result.all()]

    async def record_fill(
        self,
        *,
        account_id: int,
        order_id: int,
        price: Decimal,
        qty: Decimal,
        fee: Decimal,
        fee_rate: Decimal,
        is_maker: bool,
        realized_pnl: Decimal,
        ts: datetime,
    ) -> None:
        self.session.add(
            FillRow(
                account_id=account_id,
                order_id=order_id,
                price=price,
                qty=qty,
                fee=fee,
                fee_rate=fee_rate,
                is_maker=is_maker,
                realized_pnl=realized_pnl,
                ts=ts,
            )
        )

    async def record_live_fill(self, *, account_id: int, order_id: int, fill: ExchangeFill) -> bool:
        """交易所上报的一笔真实成交落库(实盘 Phase 3)——WebSocket 监听服务
        与 `sweep_live_reconciliation` 对账 cron 共用这一个方法,都可能观测
        到同一笔成交,靠 `(account_id, exchange_fill_id)` 的唯一约束 +
        `ON CONFLICT DO NOTHING` 去重(与 `record_funding_payment` 已验证过
        的幂等写入模式一致,不是 check-then-act)。返回是否真的插入了这一行。

        `qty` 按 `fill.side` 转成有符号数量(买正卖负)——与 `LiveTradingEngine.
        _adopt_ack` 里 `MatchResult.filled_qty` 的符号约定一致。`fee_rate`
        是由 `fee`/`price`/`qty` 反推的近似值(交易所不直接上报费率),仅供
        参考,不是这一笔成交经济结果的权威来源(权威来源是 `fee` 本身)。
        `realized_pnl` 诚实地记 0——`LiveTradingEngine` 不维护本地持仓镜像,
        没有依据算出真实已实现盈亏,不编造。
        """
        signed_qty = fill.qty if fill.side is OrderSide.BUY else -fill.qty
        notional = fill.price * fill.qty
        fee_rate = fill.fee / notional if notional != 0 else Decimal(0)
        result = await self.session.execute(
            pg_insert(FillRow)
            .values(
                account_id=account_id,
                order_id=order_id,
                price=fill.price,
                qty=signed_qty,
                fee=fill.fee,
                fee_rate=fee_rate,
                is_maker=fill.is_maker,
                realized_pnl=Decimal(0),
                ts=fill.ts,
                exchange_fill_id=fill.exchange_fill_id,
            )
            .on_conflict_do_nothing(index_elements=["account_id", "exchange_fill_id"])
            .returning(FillRow.id)
        )
        return result.first() is not None

    async def net_qty_by_instrument(self, account_id: int) -> dict[int, Decimal]:
        """按合约汇总本地成交流水的净数量(买正卖负,见 `record_live_fill`
        的符号约定)——对账 cron 用它与交易所的真实持仓比对(实盘 Phase 5)。

        **这是"本地记录说仓位应该是多少",不是"仓位是多少"。** 实盘的真实
        持仓永远以交易所为准(`LiveTradingEngine.positions()` 直接查);这个
        汇总的唯一用途是检查两者一致——不一致就说明有仓位变化没有留下本地
        成交记录(交易所侧强平、ADL、手工交易),是审计流水不完整的信号。
        """
        result = await self.session.execute(
            select(OrderRow.instrument_id, func.sum(FillRow.qty))
            .join(OrderRow, FillRow.order_id == OrderRow.id)
            .where(FillRow.account_id == account_id)
            .group_by(OrderRow.instrument_id)
        )
        return {instrument_id: qty for instrument_id, qty in result.all() if qty is not None}

    async def latest_fill_ts(self, account_id: int, instrument_id: int) -> datetime | None:
        """该账户/合约本地已知的最新一笔成交时间——`sweep_live_reconciliation`
        用它做 `fetch_my_trades(since=...)` 的游标,不必每轮都全量拉取
        整个成交历史(见 `AuthenticatedExchangeAdapter.fetch_my_trades` 的
        文档字符串)。找不到任何成交(该合约从未成交过)返回 `None`,调用方
        据此决定用多久之前的时间兜底。
        """
        result = await self.session.execute(
            select(func.max(FillRow.ts))
            .join(OrderRow, FillRow.order_id == OrderRow.id)
            .where(OrderRow.account_id == account_id, OrderRow.instrument_id == instrument_id)
        )
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # 资金费 / 杠杆变更 / 强平——都是纯粹的审计记录
    # ------------------------------------------------------------------

    async def record_funding_payment(
        self, account_id: int, instrument_id: int, payment: FundingPayment
    ) -> bool:
        """`(account_id, instrument_id, funding_time)` 是复合主键——**用
        `ON CONFLICT DO NOTHING` 而不是普通 INSERT**,因为幂等性不能只靠
        调用方先查 `funding_payment_exists` 再插(check-then-act):多个
        arq worker 副本、或未来这条结算路径被别的调用方并发触发,都可能
        在查完之后、插入之前的窗口里插进另一次结算,普通 INSERT 会撞主键
        抛 `IntegrityError`,把当次扫描里同一账户后续所有合约的结算全部
        中断。返回是否真的插入了这一行,调用方据此决定要不要把这次结算
        应用到账户状态上——插入失败(已存在)就说明别处已经结算过这个槽位,
        这次的账户变更必须丢弃,不能重复入账。
        """
        result = await self.session.execute(
            pg_insert(FundingPaymentRow)
            .values(
                account_id=account_id,
                instrument_id=instrument_id,
                funding_time=payment.funding_time,
                rate=payment.rate,
                position_qty=payment.position_qty,
                mark_price=payment.mark_price,
                amount=payment.amount,
            )
            .on_conflict_do_nothing(
                index_elements=["account_id", "instrument_id", "funding_time"]
            )
            .returning(FundingPaymentRow.account_id)
        )
        return result.first() is not None

    async def list_funding_payments(
        self, account_id: int, *, limit: int = 200
    ) -> list[FundingPaymentRow]:
        result = await self.session.execute(
            select(FundingPaymentRow)
            .where(FundingPaymentRow.account_id == account_id)
            .order_by(FundingPaymentRow.funding_time.desc())
            .limit(limit)
        )
        return list(result.scalars())

    async def funding_payment_exists(
        self, account_id: int, instrument_id: int, funding_time: datetime
    ) -> bool:
        """`(account_id, instrument_id, funding_time)` 是 `FundingPaymentRow` 的
        复合主键——这个槽位结算过当且仅当这一行存在,不需要另外维护一份
        "上次结算到哪了"的状态。给资金费定时扫描任务(`app/worker.py`)做
        幂等性判断用:同一槽位被扫到两次(轮询周期与结算周期没对齐时会发生)
        不应该重复入账。
        """
        row = await self.session.get(FundingPaymentRow, (account_id, instrument_id, funding_time))
        return row is not None

    async def liquidation_loss_total(
        self, account_id: int, *, since: datetime, until: datetime
    ) -> Decimal:
        """区间内强平损失合计(正数 = 损失)。

        **数据源是 `liquidation_events` 而不是 `fills`**,因为模拟盘的
        `_check_liquidation` 不写成交行 —— 这正是盈亏归因此前漏掉整整一项
        的原因。两个数据源互不重叠,不会重复计数。
        """
        result = await self.session.execute(
            select(func.coalesce(func.sum(LiquidationEventRow.loss), 0)).where(
                LiquidationEventRow.account_id == account_id,
                LiquidationEventRow.ts >= since,
                LiquidationEventRow.ts <= until,
            )
        )
        return Decimal(result.scalar_one())

    async def attribution_by_instrument(
        self, account_id: int, *, since: datetime, until: datetime
    ) -> list[tuple[int, Decimal, Decimal, Decimal, int]]:
        """按合约汇总盈亏来源:`(instrument_id, 价格盈亏, 手续费, 资金费净收, 成交笔数)`。

        **在数据库里聚合,不是把几万行成交拉回来再用 Python 求和。** 这个
        查询天生就是 `GROUP BY`,拉回来只是为了加起来纯属浪费——而且成交
        流水是只增不减的,跑得越久拉得越多。

        三项的符号约定与 `app/backtest/metrics.py::compute_report` **逐字
        一致**,这是整个方法最要紧的地方:`realized_pnl` 是毛价格盈亏、
        `fee` 正数表示成本、资金费 `amount` 正数表示**收到**。对齐之后
        实盘归因与回测归因可以直接并排比较,而那正是做这件事的理由——
        否则两边各有一套定义,"实盘比回测差"就永远说不清是策略退化还是
        口径不同。

        资金费与成交分别 `GROUP BY` 之后在 Python 里按 instrument_id 合并:
        两张表的时间列不同(`fills.ts` / `funding_payments.funding_time`),
        硬凑成一个 SQL 会得到一个既难读又容易在某一边缺行时丢数据的 FULL
        OUTER JOIN。
        """
        fills_rows = await self.session.execute(
            select(
                OrderRow.instrument_id,
                func.coalesce(func.sum(FillRow.realized_pnl), 0),
                func.coalesce(func.sum(FillRow.fee), 0),
                func.count(FillRow.id),
            )
            .join(OrderRow, FillRow.order_id == OrderRow.id)
            .where(
                FillRow.account_id == account_id,
                FillRow.ts >= since,
                FillRow.ts <= until,
            )
            .group_by(OrderRow.instrument_id)
        )
        funding_rows = await self.session.execute(
            select(
                FundingPaymentRow.instrument_id,
                func.coalesce(func.sum(FundingPaymentRow.amount), 0),
            )
            .where(
                FundingPaymentRow.account_id == account_id,
                FundingPaymentRow.funding_time >= since,
                FundingPaymentRow.funding_time <= until,
            )
            .group_by(FundingPaymentRow.instrument_id)
        )
        funding_by_instrument = {row[0]: row[1] for row in funding_rows}

        merged: dict[int, tuple[Decimal, Decimal, Decimal, int]] = {}
        for instrument_id, price_pnl, fees, fill_count in fills_rows:
            merged[instrument_id] = (
                price_pnl,
                fees,
                funding_by_instrument.pop(instrument_id, Decimal(0)),
                fill_count,
            )
        # 只收过资金费、这段区间内没有成交的合约同样要出现——一个长期持有
        # 不动的仓位,它的全部盈亏来源就是资金费,漏掉它归因就对不上账。
        for instrument_id, amount in funding_by_instrument.items():
            merged[instrument_id] = (Decimal(0), Decimal(0), amount, 0)

        return [
            (instrument_id, price_pnl, fees, funding, count)
            for instrument_id, (price_pnl, fees, funding, count) in merged.items()
        ]

    async def list_accounts_for_equity_sampling(self) -> list[int]:
        """需要定期记录权益的账户 id——**配了自动调仓的、或者是实盘的**。

        为什么是这两类而不是全部账户:权益时序有两个用途,回撤熔断的基线
        (只有配了自动调仓的账户会用到)和净值曲线(真金白银的账户才值得
        为它每分钟去交易所查一次)。一个建来随手试两笔的模拟盘账户两样都
        不需要,给它采样只是白白写库。

        **配了自动调仓就采,不管 `enabled` 是不是 true。** 用户往往先建配置、
        观察一阵再打开开关;等到打开那一刻才开始采样的话,回撤基线是空的,
        第一次熔断判定完全无据可依(`evaluate` 在没有历史时返回 None,也就是
        放行)——恰恰是最需要看住的头几个小时里闸门大开。

        与 `list_accounts_with_open_positions` 同样不按 `user_id` 过滤,
        理由见那个方法的文档字符串。
        """
        result = await self.session.execute(
            select(AccountRow.id)
            .outerjoin(AutoTradeConfigRow, AutoTradeConfigRow.account_id == AccountRow.id)
            .where(
                (AutoTradeConfigRow.account_id.is_not(None))
                | (AccountRow.mode == AccountMode.LIVE)
            )
            .order_by(AccountRow.id)
        )
        return list(result.scalars())

    async def list_accounts_with_open_positions(self) -> list[int]:
        """全系统范围内持有非空仓位的账户 id——不按 `user_id` 过滤。

        资金费结算扫描(`app/worker.py::settle_paper_funding`)是内部维护
        任务,不是暴露给某个用户的查询接口,理应扫描全部用户的账户;
        `TradingRepository` 本身从 Task 23 起就不是 `ScopedRepository`
        (Task 32 已把这一点作为安全发现记录在案),这里沿用同样的"仓储不
        作用域、由调用方按场景决定要不要限定用户"的既有设计,不是新开的口子
        ——调用方是内部任务而非 REST 端点,不经过用户鉴权也不会外泄。
        `positions` 表本身就等价于"有仓位"(见 `upsert_position` 的注释:
        归零即删行),不需要额外过滤 `qty != 0`。

        **排除 `AccountMode.LIVE`。** 这个方法的两个调用方
        (`_sweep_funding`/`_sweep_liquidations`)分别用 `PaperTradingEngine`
        本地重算资金费与强平——那套计算是"模拟"这两件事在模拟盘该怎么发生,
        对实盘账户完全不适用:真实资金费由交易所自动结算,真实强平由交易所
        自己的引擎执行,我们本地这套纯本地近似算法如果被喂进一个实盘账户,
        最坏情况是本地判定"应该强平"、在**我们自己的数据库**里平仓、撤单、
        记一笔强平事件——而交易所那边的真实仓位/挂单完全没变,造成本地记录
        与真实状态的灾难性错位。实盘账户的资金费/强平信息只能来自交易所
        自己上报的真实事件(Phase 3 的 WebSocket 监听 + 对账 cron),不是这套
        本地模拟逻辑的适用范围。
        """
        result = await self.session.execute(
            select(PositionRow.account_id)
            .join(AccountRow, PositionRow.account_id == AccountRow.id)
            .where(AccountRow.mode != AccountMode.LIVE)
            .distinct()
        )
        return list(result.scalars())

    async def record_leverage_change(
        self, account_id: int, instrument_id: int, ts: datetime, from_leverage: int, to_leverage: int
    ) -> None:
        self.session.add(
            LeverageChangeRow(
                account_id=account_id,
                instrument_id=instrument_id,
                ts=ts,
                from_leverage=from_leverage,
                to_leverage=to_leverage,
            )
        )

    async def record_liquidation(
        self, account_id: int, instrument_id: int, ts: datetime, event: LiquidationEvent
    ) -> None:
        self.session.add(
            LiquidationEventRow(
                account_id=account_id,
                instrument_id=instrument_id,
                ts=ts,
                qty=event.qty,
                price=event.price,
                loss=event.loss,
            )
        )


def _order_row_to_domain(row: OrderRow, symbol_by_instrument_id: Mapping[int, str]) -> DomainOrder:
    symbol = symbol_by_instrument_id.get(row.instrument_id, "")
    return DomainOrder(
        symbol=symbol,
        side=OrderSide(row.side),
        order_type=OrderType(row.type),
        qty=row.qty,
        price=row.price,
        stop_price=row.stop_price,
        reduce_only=row.reduce_only,
        time_in_force=TimeInForce(row.time_in_force),
        client_order_id=row.client_order_id,
    )
