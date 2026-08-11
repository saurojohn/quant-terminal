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

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import (
    AccountMode,
    MarginMode,
    OrderSide,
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
from app.models.account import Account as AccountRow
from app.models.account import Fill as FillRow
from app.models.account import FundingPayment as FundingPaymentRow
from app.models.account import LeverageChange as LeverageChangeRow
from app.models.account import LiquidationEvent as LiquidationEventRow
from app.models.account import Order as OrderRow
from app.models.account import Position as PositionRow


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
        )
        self.session.add(account)
        await self.session.flush()
        return account

    async def get_account_row(self, account_id: int) -> AccountRow | None:
        return await self.session.get(AccountRow, account_id)

    async def list_accounts(self, user_id: int) -> list[AccountRow]:
        """前端(Task 25)刷新页面后要能找回之前建过的账户——没有这个查询,
        每次刷新都只能新建一个,账户会无限堆积。
        """
        # 按自增主键倒序,不用 `created_at`——同一事务里连续插入的两行时间戳
        # 可能精度相同而相等,主键是唯一能保证"先后顺序"的单调依据。
        result = await self.session.execute(
            select(AccountRow).where(AccountRow.user_id == user_id).order_by(AccountRow.id.desc())
        )
        return list(result.scalars())

    async def set_wallet_balance(self, account_id: int, wallet_balance: Decimal) -> None:
        row = await self.session.get(AccountRow, account_id)
        if row is not None:
            row.wallet_balance = wallet_balance

    # ------------------------------------------------------------------
    # 持仓:领域 Account 的重建与持久化
    # ------------------------------------------------------------------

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
        )
        self.session.add(row)
        await self.session.flush()
        return row.id

    async def update_order_status(self, order_id: int, status: OrderStatus) -> None:
        row = await self.session.get(OrderRow, order_id)
        if row is not None:
            row.status = status

    async def list_orders(self, account_id: int, *, limit: int = 200) -> list[OrderRow]:
        result = await self.session.execute(
            select(OrderRow)
            .where(OrderRow.account_id == account_id)
            .order_by(OrderRow.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars())

    async def list_fills(self, account_id: int, *, limit: int = 200) -> list[tuple[FillRow, OrderRow]]:
        """成交表本身不存 `account_id`(只挂在 `order_id` 下),按账户查询
        必须经 `Order` 一跳——这里把配对的 `OrderRow` 一起带出来,调用方
        用它拿 `instrument_id`/`symbol`,不必再单独查一次订单。
        """
        result = await self.session.execute(
            select(FillRow, OrderRow)
            .join(OrderRow, FillRow.order_id == OrderRow.id)
            .where(OrderRow.account_id == account_id)
            .order_by(FillRow.ts.desc())
            .limit(limit)
        )
        return [(fill, order) for fill, order in result.all()]

    async def record_fill(
        self,
        *,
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
        """
        result = await self.session.execute(select(PositionRow.account_id).distinct())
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
