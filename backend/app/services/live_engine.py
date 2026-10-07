"""实盘引擎(实盘 Phase 2)——一个实盘账户的下单/撤单编排 + 幂等提交状态机。

**与 `PaperTradingEngine` 最根本的区别**:那边的账户/持仓/权益 100% 由
本地成交推算(见其模块文档字符串);这里反过来,真实状态只信交易所自己
上报的数字——`positions()`/`account_overview()` 直接查
`AuthenticatedExchangeAdapter.fetch_positions()`/`fetch_balance()`,本地
`Order` 表只是提交流水的审计记录,不参与任何权益/保证金计算。这个引擎
不维护本地持仓账本,也不该维护——那正是模拟盘与实盘的本质区别。

**不写 `Fill` 行**——真实成交的价格、手续费、maker/taker、已实现盈亏这些
字段需要交易所自己的成交回报(trade)数据,下单响应本身给不了可靠的
版本(市价单提交响应可能带一个近似的 `average`,限价挂单响应更是完全没有
成交信息)。这些字段由 Phase 3(WebSocket 监听 + 对账 cron)从交易所的
真实成交流水回填,伪造在这里写等于编造财务数据。

**幂等下单状态机是本文件存在的核心理由**——见 `place_order()` 的文档
字符串,以及 `app/exchanges/base.py::AuthenticatedExchangeAdapter.
place_order` 的"下单绝不重试"约束。
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import ccxt
from redis.asyncio import Redis

from app.domain.enums import (
    AccountMode,
    OrderSide,
    OrderSource,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from app.domain.instruments import Instrument
from app.engine.account import Account as DomainAccount
from app.engine.matching import MatchResult
from app.engine.orders import Order as DomainOrder
from app.engine.orders import Rejection
from app.engine.position import Position as DomainPosition
from app.engine.spec import InstrumentSpec
from app.exchanges.base import ExchangeOrderAck, ExchangePosition, LiveExchangeAdapter
from app.models.account import Account as AccountRow
from app.observability import metrics
from app.observability.notify import NotifyLevel, notify
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import PendingOrder, TradingRepository
from app.services.liquidation_fee import effective_liquidation_fee_rate
from app.services.live_adapter_factory import build_authenticated_adapter
from app.services.paper_engine import (
    AccountSnapshot,
    LeverageResult,
    OrderPreview,
    PlaceOrderResult,
    PositionView,
    UnknownSymbolError,
)
from app.services.realtime import LAST_TRADE_KEY, MARK_PRICE_KEY

logger = logging.getLogger(__name__)


CLIENT_ORDER_ID_LENGTH = 28
"""自动生成的 client order id 长度。**不能用完整的 32 位 hex。** Gate.io(主交易所)
要求自定义 id 不超过 28 个字符(不含它补的 `t-` 前缀),ccxt 对更长的直接抛
`BadRequest`——那是业务性错误,`place_order` 会把订单标成 `REJECTED`,于是每一笔
自动生成 id 的订单都会被拒。其它三家的上限都不低于 32,28 位 hex(112 位随机)
对它们同样足够唯一。"""


def new_client_order_id() -> str:
    return uuid4().hex[:CLIENT_ORDER_ID_LENGTH]


class LiveAccountMisconfiguredError(ValueError):
    """账户不是实盘账户,或还没有配置交易所凭据——正常操作流程不会撞到
    (创建实盘账户与存凭据是同一次请求的一部分,见 `app/api/live_
    accounts.py::create_live_account`),这里是防御性校验,不是预期路径。
    """


class LiveExchangeUnavailableError(RuntimeError):
    """查询/操作交易所真实状态失败(凭据失效、网络故障、限频等)——
    `app/api/paper.py` 据此映射成 422(`is_auth_error=True`,明确是凭据
    问题)或 502(其它一切,与 `app/api/live_accounts.py::test_connection`
    的既有分类一致),不能让这类异常原样冒成裸 500:那是"我们的服务器坏
    了",不是这里真正发生的"交易所现在连不上/这把 Key 不能用"。
    """

    def __init__(self, message: str, *, is_auth_error: bool) -> None:
        super().__init__(message)
        self.is_auth_error = is_auth_error


def _wrap_exchange_error(exc: ccxt.BaseError) -> LiveExchangeUnavailableError:
    return LiveExchangeUnavailableError(str(exc), is_auth_error=isinstance(exc, ccxt.AuthenticationError))


@dataclass(frozen=True)
class _SubmissionOutcome:
    result: PlaceOrderResult
    final_status: OrderStatus
    exchange_order_id: str | None


def _account_margin_ratio(
    positions: list[ExchangePosition], *, equity: Decimal
) -> Decimal | None:
    """账户级保证金率 = 全部持仓的维持保证金之和 / 权益。

    与 `app/engine/account.py::margin_ratio`(模拟盘/回测用的那个)是同一条
    公式,所以实盘和模拟盘的这个数字可以并排比较,不是两套各自定义的近似。

    **三种情况返回 None,含义都是"这个比率无从谈起",不是"很安全"**:
    没有持仓、权益非正、或者一条持仓都没能给出维持保证金(某些交易所在
    某些模式下不给)。让下游显示"—"远好过显示一个 0.00 的安全色。
    """
    if equity <= 0:
        return None
    contributions = [p.maintenance_margin for p in positions if p.maintenance_margin is not None]
    if not contributions:
        return None
    return sum(contributions, Decimal(0)) / equity


class LiveTradingEngine:
    """一个实盘账户的下单编排。不要直接构造——用 `await LiveTradingEngine.
    create(...)`,它会解密凭据、构造好认证适配器、加载一次合约规格
    (下单精度取整需要)。
    """

    def __init__(
        self,
        *,
        account_row: AccountRow,
        adapter: LiveExchangeAdapter,
        instrument_repo: InstrumentRepository,
        trading_repo: TradingRepository,
        redis: Redis | None = None,
    ) -> None:
        assert account_row.exchange is not None  # LIVE 账户恒有 exchange,见 create_live_account
        self.account_id = account_row.id
        self._row = account_row
        self._exchange = account_row.exchange
        self.adapter = adapter
        self._instrument_repo = instrument_repo
        self._trading_repo = trading_repo
        self._redis = redis
        self._instruments: dict[str, Instrument] = {}
        self._specs: dict[str, InstrumentSpec] = {}
        # 实盘 Phase 4——`app.services.auto_trading.run_auto_trading_tick`
        # 需要的持仓/权益快照,形状与 `PaperTradingEngine.account` 一致。
        # 构造时先给一个空账户占位(下单/撤单等 Phase 2 既有流程不读这个
        # 属性,不受影响),真正的实盘数据要显式调 `refresh_account()` 才会
        # 填进来——不在 `create()`/`__init__` 里自动查,因为大多数调用点
        # (`app/api/paper.py` 的人工下单/撤单/查询)根本用不到它,免得每个
        # 请求都多打两次不必要的交易所 API。
        self.account: DomainAccount = DomainAccount(
            wallet_balance=Decimal(0),
            margin_mode=account_row.margin_mode,
            position_mode=account_row.position_mode,
            positions={},
        )

    @classmethod
    async def create(
        cls,
        account_id: int,
        instrument_repo: InstrumentRepository,
        trading_repo: TradingRepository,
        *,
        redis: Redis | None = None,
    ) -> "LiveTradingEngine":
        account_row = await trading_repo.get_account_row(account_id)
        if account_row is None:
            raise ValueError(f"账户 {account_id} 不存在")
        if account_row.mode is not AccountMode.LIVE:
            raise LiveAccountMisconfiguredError(f"账户 {account_id} 不是实盘账户")
        credentials = await trading_repo.get_credentials(account_id)
        if credentials is None:
            raise LiveAccountMisconfiguredError(f"账户 {account_id} 还没有配置交易所凭据")

        adapter = build_authenticated_adapter(account_row, credentials)
        # 下单前的精度取整(`round_price`/`round_qty`)与"张↔标的数量"换算
        # 都依赖已加载的合约规格——与 `AuthenticatedExchangeAdapter.
        # fetch_positions` 的既有前提一致。
        await adapter.fetch_instruments()

        return cls(
            account_row=account_row,
            adapter=adapter,
            instrument_repo=instrument_repo,
            trading_repo=trading_repo,
            redis=redis,
        )

    @property
    def account_row(self) -> AccountRow:
        return self._row

    # ------------------------------------------------------------------
    # 只读查询——真实状态永远来自交易所,不是本地推算
    # ------------------------------------------------------------------

    async def account_overview(self) -> AccountSnapshot:
        try:
            balance = await self.adapter.fetch_balance()
            # **多一次 `fetch_positions` 是为了把保证金率补上。**
            # `fetchBalance` 统一层确实不给这个数(原来的注释没写错),但
            # 逐条持仓给得出维持保证金,账户级保证金率按定义就是它们的和
            # 除以权益——与 `app/engine/account.py::margin_ratio` 同一条公式。
            #
            # 在此之前这个字段对实盘恒为 None,而前端的 `marginRatioLevel(null)`
            # 返回 "safe":**实盘账户的保证金率卡片永远显示"—"且永远是安全色**,
            # 比没有这张卡片更糟——它在积极地告诉用户"一切正常"。
            positions = await self.adapter.fetch_positions()
        except ccxt.BaseError as exc:
            raise _wrap_exchange_error(exc) from exc
        return AccountSnapshot(
            equity=balance.total,
            available_margin=balance.free,
            used_margin=balance.used,
            margin_ratio=_account_margin_ratio(positions, equity=balance.total),
        )

    async def positions(self) -> list[PositionView]:
        try:
            positions = await self.adapter.fetch_positions()
        except ccxt.BaseError as exc:
            raise _wrap_exchange_error(exc) from exc
        return [
            PositionView(
                symbol=p.symbol,
                # `ExchangePosition.qty` 是无符号的(方向在 `side`),而
                # `PositionView.qty` 与模拟盘一致:正=多、负=空。不在这里加
                # 符号,空头会被下游(紧急平仓按符号选方向)当成多头。
                qty=p.qty if p.side is PositionSide.LONG else -p.qty,
                entry_price=p.entry_price,
                mark_price=p.mark_price,
                leverage=p.leverage,
                # 逐仓分配的独立保证金 ccxt 统一层没有可靠字段——见
                # Phase 2 范围说明,不在这里编造,恒为 0(与
                # `PaperTradingEngine` 全仓模式下該字段恒 0 至少形状一致,
                # 语义上"未知"与"全仓下无意义"目前共用这一个占位值)。
                isolated_margin=Decimal(0),
                unrealized_pnl=p.unrealized_pnl,
                liquidation_price=p.liquidation_price,
                # 交易所自报(Binance/OKX/Bybit)或按维持保证金推导
                # (Gate.io,它硬编码 marginRatio=None)——见
                # `ccxt_adapter._position_margin_ratio`。两家都给不出时
                # 仍然是 None,不编造。
                margin_ratio=p.margin_ratio,
            )
            for p in positions
        ]

    async def pending_orders(self) -> list[PendingOrder]:
        """当前挂在交易所的订单(实盘 Phase 5)。

        **读本地 `Order` 表,不直接查交易所。** 这看起来与本引擎"真实状态
        只信交易所"的原则相反,其实不是:前端拿到挂单是为了**撤单**,而
        撤单需要本地 `order_id`(`DELETE /orders/{order_id}`)。直接用
        `adapter.fetch_open_orders()` 拿到的是交易所侧的 id,没有本地行就
        映射不回去,列出来也撤不掉。

        本地这张表的新鲜度由两条路径保证:WebSocket 监听服务实时回写,
        对账 cron 每 30 秒兜底(见 `app/worker.py::_reconcile_account`)。
        真正被交易所成交/取消掉的订单会在一轮之内从这个列表里消失。

        `SUBMITTING`/`SUBMISSION_UNKNOWN` 刻意不算挂单——理由见
        `TradingRepository.list_live_pending_orders` 的文档字符串。
        """
        rows = await self._trading_repo.list_live_pending_order_rows(self.account_id)
        if not rows:
            return []
        # 订单行只记 `instrument_id`,`PendingOrderOut` 要的是 symbol——
        # 只查真正挂着的那几个合约的元数据,不把整张合约表拉进来。
        instruments = await self._instrument_repo.get_by_ids(
            list({row.instrument_id for row in rows})
        )
        symbol_by_id = {iid: inst.symbol for iid, inst in instruments.items()}
        return [TradingRepository.to_pending_order(row, symbol_by_id) for row in rows]

    # ------------------------------------------------------------------
    # 自动调仓接口(实盘 Phase 4)——与 `PaperTradingEngine` 同名同签名,
    # 让 `app.services.auto_trading.run_auto_trading_tick` 能对两种引擎
    # 类型一视同仁地调用,不必按类型分支。
    # ------------------------------------------------------------------

    async def resolve_spec(self, exchange: str, symbol: str) -> InstrumentSpec:
        """与 `PaperTradingEngine.resolve_spec` 同一个签名/缓存策略,数据
        来源也相同:DB 里的 `InstrumentRepository`(回填服务同步维护的
        合约规格/保证金档位),不是每次现查交易所——档位变化很少,没必要
        每次调仓都打一次额外的 API 请求。费率用这个账户创建时配置的
        `maker_fee`/`taker_fee`(与 `place_order()` 下单取整用的是同一份
        账户配置,不会对不上)。
        """
        if symbol in self._specs:
            return self._specs[symbol]
        instrument = await self._instrument_repo.get_by_symbol(exchange, symbol)
        if instrument is None:
            raise UnknownSymbolError(f"未知合约:{exchange}/{symbol}")
        spec = InstrumentSpec.from_instrument(
            instrument, tuple(instrument.margin_tiers),
            self._row.maker_fee, self._row.taker_fee, effective_liquidation_fee_rate(self._row),
        )
        self._instruments[symbol] = instrument
        self._specs[symbol] = spec
        return spec

    def instrument_for(self, symbol: str) -> Instrument | None:
        """只查内存缓存,不打网络请求——由 `resolve_spec()`/`refresh_
        account()` 填充。`run_auto_trading_tick` 用它给"当前持仓但这一轮
        候选标的池里没有"的合约找回所属交易所,调用前提是该合约至少被
        `refresh_account()` 观测到过一次(它会顺带缓存全部持仓合约)。
        """
        return self._instruments.get(symbol)

    async def current_mark_price(self, symbol: str) -> Decimal | None:
        """标记价来自 Task 8 实时采集服务写进 Redis 的哈希——与
        `PaperTradingEngine.current_mark_price` 同一个数据源。实盘账户
        不该有另一套独立的价格来源(计划文档"价格来源仍然只信 Redis 实时
        数据 + 交易所自己的成交回报,不臆造"这条约束的落地点)。没有注入
        `redis`,或者 Redis 里还没有这个合约的数据,老实返回 `None`。
        """
        if self._redis is None:
            return None
        # redis-py 的异步 hget 类型标注在 decode_responses 场景下不精确,
        # 与 `PaperTradingEngine._current_price` 同一处 `type: ignore`。
        trade_price = await self._redis.hget(  # type: ignore[misc]
            LAST_TRADE_KEY.format(exchange=self._exchange, symbol=symbol), "price"
        )
        if trade_price is not None:
            return Decimal(trade_price)
        mark = await self._redis.hget(  # type: ignore[misc]
            MARK_PRICE_KEY.format(exchange=self._exchange, symbol=symbol), "mark_price"
        )
        if mark is not None:
            return Decimal(mark)
        return None

    async def refresh_account(self) -> None:
        """从交易所现查一份账户/持仓快照,重建 `self.account`——不是持久化
        的本地账本(那正是这个引擎从设计上不该有的东西,见模块文档
        字符串),每次调用都重新查、用完即弃,只为了让 `run_auto_trading_
        tick` 能像操作 `PaperTradingEngine.account` 一样同步读取持仓。

        **`wallet_balance` 不能直接用 `balance.total`。** ccxt 统一层的
        `fetchBalance` 对合约账户返回的 `total` 通常已经是"保证金余额"
        (= 已结算余额 + 全部未实现盈亏),而这个仓库里 `Account.
        wallet_balance` 的定义是"不含浮盈浮亏"(见 `app/engine/account.py
        ::Account` 的文档字符串)——`plan_rebalance` 调用的 `equity()` 会
        在此基础上**另外再加一遍**未实现盈亏(用 `marks` 现算的标记价乘以
        持仓)。如果这里直接把 `balance.total` 当 `wallet_balance` 用,
        未实现盈亏会被算两遍,权益/可用保证金被系统性高估,进而让调仓器
        批准比实际更大的仓位——这是真金白银的风险,不是理论洁癖。正确
        做法是从 `balance.total` 里减掉交易所自己上报的未实现盈亏之和,
        "退税"回一个不含浮盈浮亏的钱包余额,再让 `equity()` 用它自己的
        `marks`(同一个 Redis 标记价来源)重新加回去——两次查询的标记价
        时刻略有差异是可接受的正常噪声,不是设计缺陷。
        """
        try:
            balance = await self.adapter.fetch_balance()
            positions = await self.adapter.fetch_positions()
        except ccxt.BaseError as exc:
            raise _wrap_exchange_error(exc) from exc

        unrealized_total = sum((p.unrealized_pnl for p in positions), Decimal(0))
        domain_positions: dict[str, DomainPosition] = {}
        for p in positions:
            signed_qty = p.qty if p.side is PositionSide.LONG else -p.qty
            domain_positions[p.symbol] = DomainPosition(
                symbol=p.symbol, qty=signed_qty, entry_price=p.entry_price, leverage=p.leverage,
            )
            if p.symbol not in self._instruments:
                instrument = await self._instrument_repo.get_by_symbol(self._exchange, p.symbol)
                if instrument is not None:
                    self._instruments[p.symbol] = instrument

        self.account = DomainAccount(
            wallet_balance=balance.total - unrealized_total,
            margin_mode=self._row.margin_mode,
            position_mode=self._row.position_mode,
            positions=domain_positions,
        )

    # ------------------------------------------------------------------
    # 下单预览——Phase 2 暂不支持,诚实拒绝而非编造保证金数字
    # ------------------------------------------------------------------

    async def preview_order(
        self,
        *,
        exchange: str,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        qty: Decimal,
        price: Decimal | None = None,
        stop_price: Decimal | None = None,
        reduce_only: bool = False,
        time_in_force: TimeInForce = TimeInForce.GTC,
    ) -> OrderPreview:
        return OrderPreview(
            accepted=False,
            rejection=Rejection(
                "not_supported", "实盘账户暂不支持下单预览(所需保证金/强平价预估),直接下单查看结果"
            ),
        )

    # ------------------------------------------------------------------
    # 杠杆调整——直接转发给交易所
    # ------------------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int, ts: datetime) -> LeverageResult:
        try:
            await self.adapter.set_leverage(symbol, leverage)
        except ccxt.BaseError as exc:
            return LeverageResult(accepted=False, rejection=str(exc))
        return LeverageResult(accepted=True)

    # ------------------------------------------------------------------
    # 下单 —— 幂等提交状态机
    # ------------------------------------------------------------------

    async def place_order(
        self,
        *,
        exchange: str,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        qty: Decimal,
        price: Decimal | None = None,
        stop_price: Decimal | None = None,
        reduce_only: bool = False,
        time_in_force: TimeInForce = TimeInForce.GTC,
        client_order_id: str | None = None,
        source: OrderSource = OrderSource.MANUAL,
        ts: datetime,
    ) -> PlaceOrderResult:
        """幂等提交流程(见计划文档「下单幂等性」章节):

        1. 生成(或复用调用方传入的)`client_order_id`,先落一行
           `status=SUBMITTING` 的本地订单——这一步先于任何网络调用,
           进程在提交前崩溃也能留下"这笔单本该被提交"的痕迹。
        2. 调用 `adapter.place_order()`,**只允许这一次尝试**。
        3. 遇到业务性错误(`ccxt.ExchangeError`,如 `InvalidOrder`/
           `InsufficientFunds`)→ 直接标 `REJECTED`,不重试:这类错误说明
           交易所在真正下单前就拒绝了这次提交,结果是确定的。
        4. 遇到网络类异常(`ccxt.NetworkError`)→ 结果不确定,转
           `_resolve_ambiguous_submission()` 处理。
        5. 成功 → 回填 `exchange_order_id` 与最终状态,提交本地事务。
        """
        if exchange != self._exchange:
            # **适配器绑死在账户自己的交易所上,下单一定发往那里。** 调用方传了
            # 别的交易所(API 请求体里的 `exchange`、或标的池混了别家的合约),
            # 订单照样发往本账户的交易所,本地订单行却挂在另一家的合约行上——
            # 成交回填、对账、持仓核对都按合约行对不上号。交易所之间同名的统一
            # 符号(如 BTC/USDT:USDT)让这种错位不会报任何错,所以在这里拒绝。
            return PlaceOrderResult(
                accepted=False,
                rejection=Rejection(
                    "exchange_mismatch",
                    f"账户在 {self._exchange} 上交易,不能提交 {exchange} 的订单",
                ),
            )
        instrument = await self._instrument_repo.get_by_symbol(exchange, symbol)
        if instrument is None:
            return PlaceOrderResult(
                accepted=False, rejection=Rejection("unknown_symbol", f"未知合约:{exchange}/{symbol}")
            )

        rounded_qty = self.adapter.round_qty(symbol, qty)
        rounded_price = self.adapter.round_price(symbol, price) if price is not None else None
        resolved_client_order_id = client_order_id or new_client_order_id()

        domain_order = DomainOrder(
            symbol=symbol, side=side, order_type=order_type, qty=rounded_qty, price=rounded_price,
            stop_price=stop_price, reduce_only=reduce_only, time_in_force=time_in_force,
            client_order_id=resolved_client_order_id,
        )
        order_id = await self._trading_repo.create_order(
            account_id=self.account_id, instrument_id=instrument.id, order=domain_order,
            status=OrderStatus.SUBMITTING, created_at_bar=ts, source=source,
        )
        await self._trading_repo.session.commit()

        try:
            ack = await self.adapter.place_order(
                symbol, side, order_type, rounded_qty, price=rounded_price,
                stop_price=stop_price,
                reduce_only=reduce_only, client_order_id=resolved_client_order_id,
                time_in_force=time_in_force,
            )
        except ccxt.NetworkError:
            logger.warning(
                "账户 %d 提交订单(client_order_id=%s)遇到网络超时,提交结果未知,进入幂等确认流程",
                self.account_id, resolved_client_order_id,
            )
            outcome = await self._resolve_ambiguous_submission(
                symbol, side, order_type, rounded_qty, rounded_price, reduce_only,
                resolved_client_order_id, order_id, time_in_force, stop_price,
            )
        except ccxt.BaseError as exc:
            await self._trading_repo.update_order_status(order_id, OrderStatus.REJECTED)
            await self._trading_repo.session.commit()
            return PlaceOrderResult(accepted=False, order_id=order_id, rejection=Rejection("exchange_rejected", str(exc)))
        else:
            outcome = self._adopt_ack(order_id, ack, rounded_qty, side)

        await self._persist_outcome(order_id, outcome)
        return outcome.result

    async def _persist_outcome(self, order_id: int, outcome: "_SubmissionOutcome") -> None:
        if outcome.exchange_order_id is not None:
            await self._trading_repo.set_order_exchange_ack(
                order_id, exchange_order_id=outcome.exchange_order_id, status=outcome.final_status
            )
        else:
            await self._trading_repo.update_order_status(order_id, outcome.final_status)
        await self._trading_repo.session.commit()

        # 幂等状态机的三条出口全部经过这里,是唯一可靠的打点位置——放在
        # `place_order` 里要分别处理正常返回/异常两条路径,容易漏掉一条。
        if outcome.final_status is OrderStatus.REJECTED:
            metric_outcome = "rejected"
        elif outcome.final_status is OrderStatus.SUBMISSION_UNKNOWN:
            metric_outcome = "submission_unknown"
        else:
            metric_outcome = "accepted"
        metrics.live_orders_submitted.labels(
            account_id=str(self.account_id), outcome=metric_outcome
        ).inc()
        if outcome.final_status is OrderStatus.SUBMISSION_UNKNOWN:
            # **唯一一种"系统自己处理不了、必须人去交易所核对"的状态。**
            # 只写日志等于发生了但没人知道——见 `notify` 模块文档字符串。
            await notify(
                NotifyLevel.CRITICAL,
                f"账户 {self.account_id} 有一笔订单提交结果不确定",
                f"本地订单 #{order_id} 停在 SUBMISSION_UNKNOWN:这笔单可能已经"
                f"在交易所成立了,也可能没有。请到交易所后台核对后手工处理。",
            )

    async def _resolve_ambiguous_submission(
        self,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        qty: Decimal,
        price: Decimal | None,
        reduce_only: bool,
        client_order_id: str,
        order_id: int,
        time_in_force: TimeInForce,
        stop_price: Decimal | None = None,
    ) -> _SubmissionOutcome:
        """提交遇到网络类异常后的确认流程——见 `place_order` 文档字符串
        第 4 步。查询本身同样只允许失败一次就停,不会无限重试查询。
        """
        try:
            found = await self.adapter.fetch_order_by_client_id(symbol, client_order_id)
        except Exception:
            logger.exception(
                "账户 %d 确认订单(client_order_id=%s)是否提交成功时查询本身失败,标 SUBMISSION_UNKNOWN,停止自动处理",
                self.account_id, client_order_id,
            )
            return self._submission_unknown(order_id, "查询提交结果时失败,需要人工核实")

        if found is not None:
            logger.info(
                "账户 %d 的订单(client_order_id=%s)确认已在交易所成立,采用查询结果",
                self.account_id, client_order_id,
            )
            return self._adopt_ack(order_id, found, qty, side)

        # 确认没查到——安全重试一次,用同一个 client_order_id。这是本状态机
        # 里唯一一次真正的重试,再失败就不再自动做任何事。
        logger.info(
            "账户 %d 的订单(client_order_id=%s)确认未在交易所成立,安全重试一次",
            self.account_id, client_order_id,
        )
        try:
            ack = await self.adapter.place_order(
                symbol, side, order_type, qty, price=price, stop_price=stop_price,
                reduce_only=reduce_only,
                client_order_id=client_order_id, time_in_force=time_in_force,
            )
        except ccxt.NetworkError:
            # 重试本身又遇到网络类异常——这次提交是否成功同样未知,而且
            # 已经用光了唯一一次允许的重试,不能再试第三次:必须停在
            # SUBMISSION_UNKNOWN,不能当作"没提交成功"标 REJECTED——那会
            # 掩盖"其实已经下单成功"的可能性。
            logger.exception(
                "账户 %d 的订单(client_order_id=%s)重试提交仍然网络超时,标 SUBMISSION_UNKNOWN,停止自动处理",
                self.account_id, client_order_id,
            )
            return self._submission_unknown(order_id, "重试提交仍然超时,需要人工核实")
        except ccxt.BaseError as exc:
            return _SubmissionOutcome(
                result=PlaceOrderResult(
                    accepted=False, order_id=order_id, rejection=Rejection("exchange_rejected", str(exc))
                ),
                final_status=OrderStatus.REJECTED,
                exchange_order_id=None,
            )
        return self._adopt_ack(order_id, ack, qty, side)

    @staticmethod
    def _submission_unknown(order_id: int, message: str) -> _SubmissionOutcome:
        return _SubmissionOutcome(
            result=PlaceOrderResult(
                accepted=False, order_id=order_id, rejection=Rejection("submission_unknown", message)
            ),
            final_status=OrderStatus.SUBMISSION_UNKNOWN,
            exchange_order_id=None,
        )

    def _adopt_ack(
        self, order_id: int, ack: ExchangeOrderAck, order_qty: Decimal, side: OrderSide
    ) -> _SubmissionOutcome:
        status = ack.status
        # ccxt 的统一状态只有 "open"/"closed" 两种活跃态(见 `ccxt_adapter.py`
        # 模块文档字符串),`_from_ccxt_order_status` 把 "closed" 一律映射成
        # `FILLED`——但 "closed" 只表示"这张单不会再变化了",不代表真的
        # 全部成交:市价单撞上流动性不足,或限价单带 IOC/FOK 的
        # `time_in_force`,都可能在只成交一部分后就被交易所判定结束。
        # 原来只在 `status is NEW` 时才做这个降级判断,漏掉了这些 "closed"
        # 但没成交完的场景,会把"只成交了一半"误记成"全部成交"。判断必须
        # 看 `filled_qty` 与下单量的实际比较,不能依赖 ccxt 状态文本本身。
        if status in (OrderStatus.NEW, OrderStatus.FILLED) and Decimal(0) < ack.filled_qty < order_qty:
            status = OrderStatus.PARTIALLY_FILLED

        fill: MatchResult | None = None
        if ack.filled_qty > 0 and ack.average_price is not None:
            signed_qty = ack.filled_qty if side is OrderSide.BUY else -ack.filled_qty
            # `is_maker` 未知——下单响应通常拿不到可靠的 maker/taker 归属,
            # 保守按 taker 处理(费率通常更高,不会让展示的成本被低估)。
            # 这只是这一次同步返回值的即时提示,不落 `Fill` 行(见模块
            # 文档字符串),Phase 3 的真实成交数据才是权威来源。
            fill = MatchResult(status=status, filled_qty=signed_qty, fill_price=ack.average_price, is_maker=False)

        return _SubmissionOutcome(
            result=PlaceOrderResult(accepted=True, order_id=order_id, fill=fill),
            final_status=status,
            exchange_order_id=ack.exchange_order_id,
        )

    # ------------------------------------------------------------------
    # 撤单
    # ------------------------------------------------------------------

    async def cancel_order_by_id(self, order_id: int) -> bool:
        row = await self._trading_repo.get_order(order_id, self.account_id)
        if row is None or row.exchange_order_id is None:
            return False

        instrument = await self._instrument_repo.get_by_ids([row.instrument_id])
        symbol = instrument[row.instrument_id].symbol if row.instrument_id in instrument else None
        if symbol is None:
            return False

        try:
            await self.adapter.cancel_order(symbol, row.exchange_order_id)
        except ccxt.BaseError as exc:
            raise _wrap_exchange_error(exc) from exc
        await self._trading_repo.update_order_status(order_id, OrderStatus.CANCELED)
        await self._trading_repo.session.commit()
        return True

    # ------------------------------------------------------------------
    # 资源释放
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """每个请求都会重新 `create()` 一个新引擎(与 `PaperTradingEngine`
        同一个无状态设计),但这里的适配器持有真实的网络连接
        (aiohttp session)——不释放会在每次请求后都留下一个不会被回收的
        连接,长期运行会耗尽文件描述符/连接池。调用方(`app/api/paper.py`)
        必须在用完引擎后调这个方法,`PaperTradingEngine` 也有同名的
        no-op 方法,两者可以被同一段调用代码无差别对待。
        """
        await self.adapter.close()
