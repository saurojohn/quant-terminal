"""模拟盘引擎(Task 23)。

**复用 Phase 3 撮合内核(AD-1),换掉的只是"行情从哪来"。** 回测按 bar 走
T+1;模拟盘按逐笔实时行情走,用 `app/engine/realtime_matching.py` 撮合。
保证金、强平、资金费、杠杆调整全部原样调用 `app/engine` 里已经验证过的
纯函数——这里只做编排与持久化,不重新发明这些计算。

**成交价与强平价的数据来源刻意分开**,这是本引擎与回测最大的结构差异:

* 挂单成交用**最新成交价**(`on_trade`)——真实交易所的订单是打进订单簿,
  成交价理应贴着市场实际成交。
* 强平判定只用**标记价**(`on_mark_price`)——标记价是交易所刻意平滑过的
  指数价,用来隔绝短时插针操纵最后成交价从而引发不该发生的强平。两条流
  分开正是为了不让这层防护在模拟盘里被悄悄合并掉。
"""

import json
import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis

from app.domain.enums import (
    MarginMode,
    OrderSide,
    OrderSource,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from app.domain.instruments import Instrument
from app.engine.account import Account as DomainAccount
from app.engine.account import (
    apply_fill_to_account,
    missing_mark_data_symbols,
    position_initial_margin,
    position_maintenance_margin,
)
from app.engine.account import available_margin as kernel_available_margin
from app.engine.account import equity as kernel_equity
from app.engine.account import margin_ratio as kernel_margin_ratio
from app.engine.account import set_leverage as kernel_set_leverage
from app.engine.account import used_margin as kernel_used_margin
from app.engine.funding import settle_funding
from app.engine.liquidation import account_liquidation_prices, liquidate
from app.engine.matching import MatchResult, SlippageModel, fee_for
from app.engine.orders import Order as DomainOrder
from app.engine.orders import Rejection, validate_order
from app.engine.position import flat_position, unrealized_pnl
from app.engine.realtime_matching import match_order_at_price
from app.engine.spec import InstrumentSpec
from app.models.account import Account as AccountRow
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import PendingOrder, TradingRepository
from app.services.collector_health import MAX_FEED_AGE
from app.services.liquidation_fee import effective_liquidation_fee_rate
from app.services.realtime import LAST_TRADE_KEY, MARK_PRICE_KEY, is_stale

PAPER_ACCOUNT_CHANNEL = "quant:paper:{account_id}"
"""模拟盘账户事件的 pub/sub 频道模板——WS 端点(Task 24)按 account_id 订阅。"""

DEFAULT_OPENING_LEVERAGE = 1
"""新开仓位在没有持仓可供 `set_leverage` 调整时使用的杠杆——与
`BacktestConfig.default_leverage`(Task 21 finding #3)同一个理由:不能
隐式吃满交易所上限。**这里固定为常量而不是每次下单可传的参数**,是因为
挂单可能在成交前经历一次服务重启:一个只存在于内存里的仓位从未落库
(`TradingRepository.upsert_position` 对 flat 仓位不写行),重启后
`create()` 重建的账户里就不会再有它。如果这个值是按订单可配的,挂单
成交时用哪个值就成了一个悬而未决的问题;固定成常量后,不管有没有经历
重启,`place_order` 与 `_settle_fill` 用的永远是同一个数,不存在这类分叉。
真要用别的杠杆,在仓位开出来之后调用 `set_leverage`——那条路径本来就有
完整的安全校验。
"""


@dataclass(frozen=True)
class PlaceOrderResult:
    accepted: bool
    order_id: int | None = None
    fill: MatchResult | None = None
    rejection: Rejection | None = None


@dataclass(frozen=True)
class LeverageResult:
    accepted: bool
    rejection: str | None = None


@dataclass(frozen=True)
class OrderPreview:
    """下单前的预估(Task 25a 下单面板要用)。**不落库、不改
    `self.account`**——纯粹是"如果这笔单现在成交,结果会是什么样"的只读
    推演,复用 `place_order` 同一段校验与 `positions()` 同一段强平价计算,
    不重新发明公式。
    """

    accepted: bool
    required_margin: Decimal | None = None
    liquidation_price: Decimal | None = None
    rejection: Rejection | None = None


@dataclass(frozen=True)
class PositionView:
    """一个持仓的查询快照。**强平价与保证金率不落库,每次现算**——见
    `account_liquidation_prices` 的文档:全仓下二者都依赖其他持仓的标记价,
    缓存到仓位字段上只会读到过期值。
    """

    symbol: str
    qty: Decimal
    entry_price: Decimal
    mark_price: Decimal | None
    leverage: int
    isolated_margin: Decimal
    unrealized_pnl: Decimal | None
    liquidation_price: Decimal | None
    margin_ratio: Decimal | None


@dataclass(frozen=True)
class AccountSnapshot:
    equity: Decimal
    available_margin: Decimal
    used_margin: Decimal
    margin_ratio: Decimal | None


logger = logging.getLogger(__name__)


class UnknownSymbolError(ValueError):
    """下单/查询涉及一个合约表里找不到的 symbol。"""


class PaperTradingEngine:
    """一个模拟盘账户的完整状态机。一个实例对应一个账户。

    不要直接 `PaperTradingEngine(...)`——用 `await PaperTradingEngine.
    create(...)`,它会从数据库把账户、持仓、挂单全部拼回来,这就是"服务
    重启后状态完整恢复"这条验收项的落地方式:重启等价于重新 `create()`
    一次,不需要另外一套"恢复流程"。
    """

    def __init__(
        self,
        *,
        account_row: AccountRow,
        account: DomainAccount,
        instrument_repo: InstrumentRepository,
        trading_repo: TradingRepository,
        instruments: dict[str, Instrument],
        specs: dict[str, InstrumentSpec],
        pending_by_symbol: dict[str, list[PendingOrder]],
        redis: Redis | None = None,
    ) -> None:
        self.account_id = account_row.id
        self._row = account_row
        # **模拟盘此前完全不计价差**:两处撮合调用都没传 `slippage`,成交
        # 按实时价原样撮合——实测同一瞬间市价买与市价卖的成交价都是 100000,
        # 价差成本为 0。`spread_bps` 为 `NULL`(默认)时这里仍然是零滑点,
        # 与这个字段加入之前逐字节等价。
        self._slippage = SlippageModel(bps=account_row.spread_bps or Decimal(0))
        # 与 `BacktestConfig.fill_requires_trade_through` 同一件事的模拟盘一侧,
        # 两处必须同进同退,否则回测与模拟盘会对同一件事给出不同答案。
        self._requires_trade_through = account_row.fill_requires_trade_through
        self.account = account
        self._instrument_repo = instrument_repo
        self._trading_repo = trading_repo
        self._instruments = instruments
        self._specs = specs
        self._pending_by_symbol = pending_by_symbol
        self._marks: dict[str, Decimal] = {}
        self._last_trade: dict[str, Decimal] = {}
        self._price_learned_at: dict[str, datetime] = {}
        """每个合约的缓存价是**本地什么时候学到的**,只给 `_current_price`
        判新鲜度用。

        **为什么另开一个 dict,而不是把 `_marks` 改成带时间戳的结构:**
        `_marks` 是原样传给内核函数的纯数据(`liquidate`/`kernel_set_leverage`
        /`validate_order`,AD-1 边界),改它的形状会波及内核契约。这里要的只是
        "这条缓存有多旧",和内核无关,所以放在旁边。

        **键是 symbol,`_last_trade` 与 `_marks` 共用一个条目**:两者都是
        "这个合约当前价"的来源,`_current_price` 里也是先看前者再看后者,
        谁最后写进来就以谁的时刻为准。
        """
        self._redis = redis

    @classmethod
    async def create(
        cls,
        account_id: int,
        instrument_repo: InstrumentRepository,
        trading_repo: TradingRepository,
        *,
        redis: Redis | None = None,
        instrument_cache: Mapping[int, Instrument] | None = None,
    ) -> "PaperTradingEngine":
        """`instrument_cache` 给批量场景用(`app/api/paper.py::list_accounts`
        给用户名下每个账户都建一次引擎,多个账户常持有同一批合约)——调用方
        已经用 `TradingRepository.list_held_instrument_ids_for_accounts()`
        跨账户批量查过一次,这里就不用再对 `instrument_repo` 单独发一次
        `get_by_ids()`。省略时(单账户场景的既有调用方式)照常自己查。
        """
        account_row = await trading_repo.get_account_row(account_id)
        if account_row is None:
            raise ValueError(f"账户 {account_id} 不存在")

        # **先取行,再从行里拿 instrument_id。** 此前是反过来的:先各发一次
        # 「这个账户涉及哪些合约」的查询,再把同一批持仓/挂单**重新查一遍**
        # 取数据——建一次引擎 6 条 SQL,而模拟盘面板每分钟要建三十多次
        # (账户概览 / 持仓 / 挂单三个接口各自 `_load_engine`)。
        # 行里本来就带着 `instrument_id`,那两次查询是纯粹多余的。
        position_rows = await trading_repo.load_position_rows(account_id)
        order_rows = await trading_repo.load_pending_order_rows(account_id)

        held_instrument_ids = {row.instrument_id for row in position_rows}
        held_instrument_ids |= {row.instrument_id for row in order_rows}
        if instrument_cache is not None:
            missing = held_instrument_ids - instrument_cache.keys()
            instruments_by_id = dict(instrument_cache)
            if missing:
                instruments_by_id.update(await instrument_repo.get_by_ids(list(missing)))
        else:
            instruments_by_id = await instrument_repo.get_by_ids(list(held_instrument_ids))

        instruments: dict[str, Instrument] = {}
        specs: dict[str, InstrumentSpec] = {}
        symbol_by_id: dict[int, str] = {}
        for instrument_id in held_instrument_ids:
            instrument = instruments_by_id.get(instrument_id)
            if instrument is None:
                continue  # 合约元数据被删了——保留持仓记录,只是暂时无法再交易它
            instruments[instrument.symbol] = instrument
            specs[instrument.symbol] = InstrumentSpec.from_instrument(
                instrument,
                tuple(instrument.margin_tiers),
                account_row.maker_fee,
                account_row.taker_fee,
                effective_liquidation_fee_rate(account_row),
            )
            symbol_by_id[instrument_id] = instrument.symbol

        account = trading_repo.domain_account_from_rows(account_row, position_rows, symbol_by_id)
        pending = trading_repo.pending_orders_from_rows(order_rows, symbol_by_id)
        pending_by_symbol: dict[str, list[PendingOrder]] = defaultdict(list)
        for item in pending:
            pending_by_symbol[item.order.symbol].append(item)

        return cls(
            account_row=account_row,
            account=account,
            instrument_repo=instrument_repo,
            trading_repo=trading_repo,
            instruments=instruments,
            specs=specs,
            pending_by_symbol=dict(pending_by_symbol),
            redis=redis,
        )

    # ------------------------------------------------------------------
    # 合约元数据解析(带缓存)
    # ------------------------------------------------------------------

    async def _resolve(self, exchange: str, symbol: str) -> InstrumentSpec:
        if symbol in self._specs:
            return self._specs[symbol]
        instrument = await self._instrument_repo.get_by_symbol(exchange, symbol)
        if instrument is None:
            raise UnknownSymbolError(f"未知合约:{exchange}/{symbol}")
        spec = InstrumentSpec.from_instrument(
            instrument,
            tuple(instrument.margin_tiers),
            self._row.maker_fee,
            self._row.taker_fee,
            effective_liquidation_fee_rate(self._row),
        )
        self._instruments[symbol] = instrument
        self._specs[symbol] = spec
        return spec

    async def resolve_spec(self, exchange: str, symbol: str) -> InstrumentSpec:
        """`_resolve` 的 public 包装——`app.services.auto_trading` 要用。

        既有的私有 `_resolve` 只在下单路径上被间接调用,只需要处理"已经
        决定要交易这个合约"的场景。自动调仓不一样:排进 top_n 但当前没有
        持仓的候选合约,需要在调 `plan_rebalance()` 之前就先把规格解析
        出来、塞进它的 `specs` 参数——`sweep_liquidations`/
        `settle_paper_funding` 都不需要这个,因为它们只处理已持仓合约。
        """
        return await self._resolve(exchange, symbol)

    # ------------------------------------------------------------------
    # 只读查询——给实时驱动(`paper_driver.py`)用,不要让它伸手进私有属性
    # ------------------------------------------------------------------

    def watched_pairs(self) -> frozenset[tuple[str, str]]:
        """引擎当前认识的 `(exchange, symbol)`——驱动据此过滤行情广播,
        不相关的合约不必转发进来。"""
        return frozenset((inst.exchange, symbol) for symbol, inst in self._instruments.items())

    def instrument_for(self, symbol: str) -> Instrument | None:
        return self._instruments.get(symbol)

    @property
    def account_row(self) -> AccountRow:
        """账户的静态配置(手续费率、结算币种等)——REST 层(Task 24)展示
        账户总览时要用,不必让调用方另外查一次数据库。
        """
        return self._row

    def mark_price(self, symbol: str) -> Decimal | None:
        return self._marks.get(symbol)

    async def current_mark_price(self, symbol: str) -> Decimal | None:
        """`mark_price()` 的无状态版本——给不依赖长驻 `PaperTradingDriver`
        攒内存缓存的调用方(资金费定时扫描,`app/worker.py`)用,语义与
        `positions()`/`account_overview()` 内部调用 `_current_price` 完全
        一致:查不到内存缓存就回 Redis 现取一次。
        """
        instrument = self._instruments.get(symbol)
        if instrument is None:
            return None
        return await self._current_price(instrument.exchange, symbol)

    # ------------------------------------------------------------------
    # 持仓/账户查询——供 REST API(Task 24)展示强平价与保证金率
    # ------------------------------------------------------------------

    async def positions(self) -> list[PositionView]:
        """**逐仓的保证金率是仓位自己的**(维持保证金 / 分配的独立保证金);
        全仓下同一账户里每个持仓的保证金率其实是同一个数——风险是账户级
        共担的,这里按持仓分别塞一份只是为了前端展示方便,不代表它们真的
        互相独立。
        """
        held = [symbol for symbol, position in self.account.positions.items() if not position.is_flat]
        if not held:
            return []

        mark_prices: dict[str, Decimal] = {}
        for symbol in held:
            instrument = self._instruments.get(symbol)
            if instrument is None:
                continue
            price = await self._current_price(instrument.exchange, symbol)
            if price is not None:
                mark_prices[symbol] = price
        self._warn_if_positions_missing_mark_data(mark_prices)

        liquidation_prices = account_liquidation_prices(self.account, self._specs, mark_prices)
        overall_ratio = kernel_margin_ratio(self.account, self._specs, mark_prices)

        views = []
        for symbol in held:
            position = self.account.positions[symbol]
            spec = self._specs.get(symbol)
            mark = mark_prices.get(symbol)
            if spec is None or mark is None:
                views.append(
                    PositionView(
                        symbol=symbol, qty=position.qty, entry_price=position.entry_price, mark_price=mark,
                        leverage=position.leverage, isolated_margin=position.isolated_margin,
                        unrealized_pnl=None, liquidation_price=None, margin_ratio=None,
                    )
                )
                continue

            if self.account.margin_mode is MarginMode.ISOLATED:
                maintenance = position_maintenance_margin(position, spec, mark)
                ratio = maintenance / position.isolated_margin if position.isolated_margin > 0 else None
            else:
                ratio = overall_ratio

            views.append(
                PositionView(
                    symbol=symbol, qty=position.qty, entry_price=position.entry_price, mark_price=mark,
                    leverage=position.leverage, isolated_margin=position.isolated_margin,
                    unrealized_pnl=unrealized_pnl(position, mark),
                    liquidation_price=liquidation_prices.get(symbol), margin_ratio=ratio,
                )
            )
        return views

    async def account_overview(self) -> AccountSnapshot:
        held = [symbol for symbol, position in self.account.positions.items() if not position.is_flat]
        mark_prices: dict[str, Decimal] = {}
        for symbol in held:
            instrument = self._instruments.get(symbol)
            if instrument is None:
                continue
            price = await self._current_price(instrument.exchange, symbol)
            if price is not None:
                mark_prices[symbol] = price
        self._warn_if_positions_missing_mark_data(mark_prices)

        return AccountSnapshot(
            equity=kernel_equity(self.account, self._specs, mark_prices),
            available_margin=kernel_available_margin(self.account, self._specs, mark_prices),
            used_margin=kernel_used_margin(self.account, self._specs, mark_prices),
            margin_ratio=kernel_margin_ratio(self.account, self._specs, mark_prices),
        )

    def _warn_if_positions_missing_mark_data(self, mark_prices: Mapping[str, Decimal]) -> None:
        """代码审查发现:`equity`/`used_margin`/`total_maintenance_margin`

        这些纯函数(AD-1)对缺 spec/标记价的持仓是**静默**跳过的——这是
        它们刻意的行为(见 `missing_mark_data_symbols` 的文档字符串),
        但"静默"不等于"没人该知道"。这里是这个引擎里少数几个允许做 IO
        的地方之一,用 `missing_mark_data_symbols` 查一遍,查到就记一条
        warning——账户的 equity/margin_ratio 在这种时候是被低估的风险,
        运维应该能在日志里看到,而不是只能靠用户自己发现账户数字不对劲。
        """
        missing = missing_mark_data_symbols(self.account, self._specs, mark_prices)
        if missing:
            logger.warning(
                "账户 %d 的 equity/margin 计算排除了缺标记价的持仓 %s——"
                "这些仓位的真实盈亏未被计入,显示的风险指标可能被低估",
                self.account_id, sorted(missing),
            )

    # ------------------------------------------------------------------
    # 当前价格:先查内存缓存,查不到再回 Redis 现取
    # ------------------------------------------------------------------

    def _cached_price_is_fresh(self, symbol: str) -> bool:
        """内存缓存里这个合约的价格是否还算数。

        判据是**本地学到它的时刻**(`_price_learned_at`),不是行情自带的
        `ts` —— 与 `realtime.is_stale` 同一个理由:两边时钟可能有偏差,真正
        关心的是"我方多久没拿到新数据了"。阈值也复用同一个
        `MAX_FEED_AGE`,全系统对"行情算不算新鲜"只有一个数。

        没有记录过写入时刻就判为不新鲜(fail-closed):拿不准的时候应该回
        Redis 现取一次,而不是拿一个来路不明的缓存值去成交。
        """
        learned = self._price_learned_at.get(symbol)
        if learned is None:
            return False
        return datetime.now(UTC) - learned <= MAX_FEED_AGE

    async def _current_price(self, exchange: str, symbol: str) -> Decimal | None:
        """**API 层每次请求都会重新 `create()` 一个引擎**(Task 24:无状态,
        单次操作,复用 Task 23 已经验证过的重启恢复路径)——这意味着
        `_last_trade`/`_marks` 大概率是空的,不能只指望长驻的
        `PaperTradingDriver` 替它们攒数据。这里在内存缓存查不到时,直接去
        Task 8 的 `RealtimeCollector` 写在 Redis 里的哈希现取一次,取到了
        顺带缓存进内存,给同一次请求内的后续查询复用。
        """
        # **内存缓存也要过新鲜度检查,理由和下面读 Redis 时一模一样。**
        # `PaperTradingDriver` 持有的是**长驻**引擎,这两个 dict 靠推送更新——
        # 行情流死掉时不会有任何异常,它们只是停在最后一个值上,而这条捷径
        # 原本直接把那个冻结的值当"当前价"返回,连下面刚加的检查都走不到。
        # (自动调仓每轮 `create()` 一个新引擎、缓存是空的,所以那条路径不受
        # 影响;受影响的是驱动器长驻的那条:强平扫描、资金费结算。)
        if self._cached_price_is_fresh(symbol):
            if symbol in self._last_trade:
                return self._last_trade[symbol]
            if symbol in self._marks:
                return self._marks[symbol]
        if self._redis is None:
            return None

        # **必须读整个哈希再判新鲜度,不能只 hget 出价格。**
        # 采集器每条记录都带 `received_at`,写入侧的注释写得很直白:"时间戳是
        # 必需的:消费方要靠它判断数据是否陈旧。没有它就无法区分'价格没变'和
        # '数据流死了'"。而这里原本只取 `price`,于是流死掉之后 key 仍然在、
        # 值仍然读得出来,引擎就一直拿它当"当前价"——只有 key **不存在**时
        # 才会回退到标记价,key 存在但**陈旧**时不会。
        #
        # 实测(2026-09-02 15:36):采集器的成交流在 13:56 死了、标记价流还
        # 活着,于是引擎用 100 分钟前的成交价下单,而新鲜的标记价就躺在
        # 旁边的 key 里 —— BTC 77018.4(@13:56)vs 77263.1(@15:36),
        # 那一轮的 H/USDT:USDT 成交在 0.07559,当时真实标记价 0.07892,差 4.4%。
        # redis-py 的异步 hgetall 类型标注在 decode_responses 场景下不精确。
        trade: dict[str, str] = await self._redis.hgetall(  # type: ignore[misc]
            LAST_TRADE_KEY.format(exchange=exchange, symbol=symbol)
        )
        if trade and "price" in trade and not is_stale(trade, MAX_FEED_AGE):
            price = Decimal(trade["price"])
            self._last_trade[symbol] = price
            self._price_learned_at[symbol] = datetime.now(UTC)
            return price

        mark: dict[str, str] = await self._redis.hgetall(  # type: ignore[misc]
            MARK_PRICE_KEY.format(exchange=exchange, symbol=symbol)
        )
        if mark and "mark_price" in mark and not is_stale(mark, MAX_FEED_AGE):
            price = Decimal(mark["mark_price"])
            self._marks[symbol] = price
            self._price_learned_at[symbol] = datetime.now(UTC)
            return price

        # **两个都陈旧就返回 None,不要退而求其次拿旧价顶上。**
        # 调用方对 None 的处理是安全的:`plan_rebalance` 拿不到某个标的的价
        # 就跳过它,自动调仓因此少做一笔而不是按虚构的价格做一笔。
        return None

    # ------------------------------------------------------------------
    # 账户事件发布——WS(Task 24)订阅同一个频道转发给客户端
    # ------------------------------------------------------------------

    async def _publish(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._redis is None:
            return
        channel = PAPER_ACCOUNT_CHANNEL.format(account_id=self.account_id)
        await self._redis.publish(channel, json.dumps({"type": event_type, **payload}))

    async def _publish_position(self, symbol: str) -> None:
        position = self.account.position(symbol)
        if position is None or position.is_flat:
            await self._publish("position", {"symbol": symbol, "flat": True})
        else:
            await self._publish(
                "position",
                {
                    "symbol": symbol,
                    "flat": False,
                    "qty": str(position.qty),
                    "entry_price": str(position.entry_price),
                    "leverage": position.leverage,
                },
            )

    # ------------------------------------------------------------------
    # 下单预览(不落库)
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
        spec = await self._resolve(exchange, symbol)
        order = DomainOrder(
            symbol=symbol, side=side, order_type=order_type, qty=qty, price=price,
            stop_price=stop_price, reduce_only=reduce_only, time_in_force=time_in_force,
        )

        reference_price = price if price is not None else await self._current_price(exchange, symbol)
        if reference_price is None:
            return OrderPreview(
                accepted=False,
                rejection=Rejection("no_market_data", f"{symbol} 暂无行情数据,无法估算保证金"),
            )

        # 与 place_order 同一段校验账户构造逻辑——见那边的注释。这里全程
        # 只操作局部变量 `validation_account`,`self.account` 不动一下。
        validation_account = self.account
        if validation_account.position(symbol) is None:
            validation_account = validation_account.with_position(
                flat_position(symbol, min(DEFAULT_OPENING_LEVERAGE, spec.max_leverage))
            )

        rejection = validate_order(
            order, spec, validation_account, self._specs, self._marks, reference_price,
            opening_leverage=min(DEFAULT_OPENING_LEVERAGE, spec.max_leverage),
        )
        if rejection is not None:
            return OrderPreview(accepted=False, rejection=rejection)

        if order.reduce_only:
            # 只减仓不会开新的保证金占用,也不会产生新的强平价——沿用当前的。
            marks = {**self._marks, symbol: reference_price}
            liquidation_prices = account_liquidation_prices(validation_account, self._specs, marks)
            return OrderPreview(accepted=True, required_margin=Decimal(0), liquidation_price=liquidation_prices.get(symbol))

        # 推演这笔成交后的假想仓位——只在局部变量里做,不触碰 self.account。
        # 立即成交在这个引擎里只有 taker 一种可能(见 `_settle_fill` 同一笔
        # 手续费的处理):挂单要等真的被触及才会按 maker 费率结算,预览的
        # 前提就是"假设它现在立刻成交",所以这里手续费只按 taker 算。
        position = validation_account.position(symbol) or flat_position(symbol, DEFAULT_OPENING_LEVERAGE)
        fill_qty = qty if side is OrderSide.BUY else -qty
        fee = fee_for(spec, fill_qty, reference_price, is_maker=False)
        hypothetical_account, _ = apply_fill_to_account(
            validation_account, position, spec, fill_qty, reference_price, fee
        )
        marks = {**self._marks, symbol: reference_price}

        required_margin = position_initial_margin(
            hypothetical_account.position(symbol) or flat_position(symbol, position.leverage),
            spec,
            reference_price,
        )
        liquidation_prices = account_liquidation_prices(hypothetical_account, self._specs, marks)
        return OrderPreview(
            accepted=True,
            required_margin=required_margin,
            liquidation_price=liquidation_prices.get(symbol),
        )

    # ------------------------------------------------------------------
    # 下单 / 撤单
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
        spec = await self._resolve(exchange, symbol)
        order = DomainOrder(
            symbol=symbol,
            side=side,
            order_type=order_type,
            qty=qty,
            price=price,
            stop_price=stop_price,
            reduce_only=reduce_only,
            time_in_force=time_in_force,
            client_order_id=client_order_id,
        )

        reference_price = price if price is not None else await self._current_price(exchange, symbol)
        if reference_price is None:
            return PlaceOrderResult(
                accepted=False,
                rejection=Rejection("no_market_data", f"{symbol} 暂无行情数据,无法估算保证金"),
            )

        # 校验用的账户:这个 symbol 还没有持仓时,临时垫一个空仓位才能算出
        # 保证金占用。**不直接改 `self.account`**——校验没通过时不需要回滚
        # 任何东西,这正是上一版的 bug:先改了 `self.account` 再校验,校验
        # 失败时那个占位仓位却留在了账户里,凭空多出一条不存在的持仓。
        validation_account = self.account
        if validation_account.position(symbol) is None:
            validation_account = validation_account.with_position(
                flat_position(symbol, min(DEFAULT_OPENING_LEVERAGE, spec.max_leverage))
            )

        rejection = validate_order(
            order, spec, validation_account, self._specs, self._marks, reference_price,
            opening_leverage=min(DEFAULT_OPENING_LEVERAGE, spec.max_leverage),
        )
        if rejection is not None:
            return PlaceOrderResult(accepted=False, rejection=rejection)

        # 校验通过,占位仓位才真正生效——空仓位本身不会被落库
        # (`TradingRepository.upsert_position` 对 flat 仓位只删不插),它
        # 存在的唯一意义是让 `_settle_fill` 后续(不管是立即成交还是挂单
        # 之后才成交)读到"这个 symbol 开仓该用的杠杆"。
        self.account = validation_account

        instrument = self._instruments[symbol]
        match_price = await self._current_price(exchange, symbol)
        result: MatchResult | None = None
        if match_price is not None:
            result = match_order_at_price(
                order, spec, match_price, is_new_order=True, slippage=self._slippage,
                requires_trade_through=self._requires_trade_through,
            )

        if result is not None and result.status is OrderStatus.REJECTED:
            return PlaceOrderResult(accepted=False, rejection=Rejection("post_only", result.reason or ""))

        status = OrderStatus.FILLED if result is not None and result.filled else OrderStatus.NEW
        order_id = await self._trading_repo.create_order(
            account_id=self.account_id,
            instrument_id=instrument.id,
            order=order,
            status=status,
            created_at_bar=ts,
            source=source,
        )

        if result is not None and result.filled:
            await self._settle_fill(instrument.id, order_id, order, result, ts)
        elif result is not None and result.status is OrderStatus.CANCELED:
            await self._trading_repo.update_order_status(order_id, OrderStatus.CANCELED)
        else:
            pending = PendingOrder(id=order_id, instrument_id=instrument.id, order=order)
            self._pending_by_symbol.setdefault(symbol, []).append(pending)

        await self._trading_repo.session.commit()
        return PlaceOrderResult(accepted=True, order_id=order_id, fill=result)

    async def cancel_order(self, symbol: str, order_id: int) -> bool:
        pending_list = self._pending_by_symbol.get(symbol, [])
        remaining = [p for p in pending_list if p.id != order_id]
        if len(remaining) == len(pending_list):
            return False
        self._pending_by_symbol[symbol] = remaining
        await self._trading_repo.update_order_status(order_id, OrderStatus.CANCELED)
        await self._trading_repo.session.commit()
        return True

    async def pending_orders(self) -> list[PendingOrder]:
        """REST 层(Task 24)查"当前挂单"用——按 symbol 分桶是撮合内部的
        组织方式,对外展平成一张表更符合 API 的直觉。

        **这里不需要 await 任何东西,声明成 async 纯粹是为了与
        `LiveTradingEngine.pending_orders()` 签名一致**(那边必须查库):
        `app/api/paper.py` 用同一段代码处理两种引擎,签名不一致就要在调用点
        分支判断引擎类型,那正是 `trading_engine_factory` 想消灭的东西。
        """
        return [item for items in self._pending_by_symbol.values() for item in items]

    async def cancel_order_by_id(self, order_id: int) -> bool:
        """REST 的 `DELETE /orders/{id}` 只有 id,不该要求调用方另外传
        symbol——挂单按 symbol 分桶是引擎内部的组织方式,这里做一次线性
        扫描把它翻译成`cancel_order` 需要的 `(symbol, id)`。挂单数量在
        单账户场景下不会大到这点开销值得优化掉。
        """
        for symbol, items in self._pending_by_symbol.items():
            if any(item.id == order_id for item in items):
                return await self.cancel_order(symbol, order_id)
        return False

    # ------------------------------------------------------------------
    # 逐笔成交价驱动:挂单撮合
    # ------------------------------------------------------------------

    async def on_trade(self, symbol: str, price: Decimal, ts: datetime) -> None:
        self._last_trade[symbol] = price
        self._price_learned_at[symbol] = datetime.now(UTC)
        pending = self._pending_by_symbol.get(symbol, [])
        if not pending:
            return

        spec = self._specs.get(symbol)
        if spec is None:
            return

        still_pending: list[PendingOrder] = []
        changed = False
        for item in pending:
            result = match_order_at_price(
                item.order, spec, price, is_new_order=False, slippage=self._slippage,
                requires_trade_through=self._requires_trade_through,
            )
            if result.filled:
                await self._settle_fill(item.instrument_id, item.id, item.order, result, ts)
                changed = True
            elif result.status is OrderStatus.CANCELED:
                await self._trading_repo.update_order_status(item.id, OrderStatus.CANCELED)
                changed = True
            else:
                still_pending.append(item)

        self._pending_by_symbol[symbol] = still_pending
        if changed:
            await self._trading_repo.session.commit()

    async def _settle_fill(
        self, instrument_id: int, order_id: int, order: DomainOrder, result: MatchResult, ts: datetime
    ) -> None:
        assert result.fill_price is not None
        position = self.account.position(order.symbol) or flat_position(order.symbol, DEFAULT_OPENING_LEVERAGE)
        spec = self._specs[order.symbol]
        self.account, effect = apply_fill_to_account(
            self.account, position, spec, result.filled_qty, result.fill_price, result.fee
        )
        # **不用 `effect.position` 落库**——逐仓下 `apply_fill_to_account`
        # 已经把 `isolated_margin` 重新定过靶,那份更新只体现在返回的
        # `self.account` 里,`effect.position` 仍是 `apply_fill` 自己那份
        # 没碰过 `isolated_margin` 的原始输出(AD-9)。
        new_position = self.account.position(order.symbol) or flat_position(order.symbol, position.leverage)

        await self._trading_repo.record_fill(
            account_id=self.account_id,
            order_id=order_id,
            price=result.fill_price,
            qty=result.filled_qty,
            fee=result.fee,
            fee_rate=spec.maker_fee if result.is_maker else spec.taker_fee,
            is_maker=result.is_maker,
            realized_pnl=effect.realized_pnl,
            ts=ts,
        )
        await self._trading_repo.update_order_status(order_id, OrderStatus.FILLED)
        await self._trading_repo.upsert_position(self.account_id, instrument_id, new_position)
        await self._trading_repo.set_wallet_balance(self.account_id, self.account.wallet_balance)

        await self._publish(
            "fill",
            {
                "symbol": order.symbol,
                "order_id": order_id,
                "qty": str(result.filled_qty),
                "price": str(result.fill_price),
                "fee": str(result.fee),
                "is_maker": result.is_maker,
                "realized_pnl": str(effect.realized_pnl),
                "ts": ts.isoformat(),
            },
        )
        await self._publish_position(order.symbol)

    # ------------------------------------------------------------------
    # 标记价驱动:强平判定
    # ------------------------------------------------------------------

    async def on_mark_price(self, symbol: str, mark_price: Decimal, ts: datetime) -> None:
        self._marks[symbol] = mark_price
        self._price_learned_at[symbol] = datetime.now(UTC)
        if self.account.position(symbol) is None:
            return  # 没有仓位就不必跑强平检查,省一次计算
        await self._check_liquidation(ts)

    async def refresh_marks(self, marks: Mapping[str, Decimal], ts: datetime) -> None:
        """批量灌入多个合约的标记价,只在灌完之后跑**一次**强平检查——给
        无长驻状态的定时扫描(`app/worker.py` 的资金费/强平 cron)用,不是
        `on_mark_price` 的简单循环封装。

        **不能用"逐个 symbol 调 `on_mark_price`"替代这个方法。** 全仓强平
        判定(`liquidate()`)依赖账户**当前已知的全部**标记价——`_marks`
        缺哪个合约,`account.py` 的风险计算就会**静默跳过**那个仓位对
        equity/维持保证金的贡献(这是内核已知的一处行为,不是这里新引入
        的)。定时扫描每次都用一个刚 `create()` 出来的全新引擎(`_marks`
        全空),如果按合约逐个调 `on_mark_price`,除最后一次之外的每一次
        强平检查都是拿着不完整的标记价集合跑的,可能得出错误结论——不是
        假设性的风险,是这个方法存在的直接原因。这里先把所有传入的标记价
        一次性写进 `_marks`,再统一跑一次强平检查,保证判定时用的是这一轮
        扫描能拿到的完整数据。
        """
        learned_at = datetime.now(UTC)
        for symbol, price in marks.items():
            self._marks[symbol] = price
            self._price_learned_at[symbol] = learned_at
        if not any(
            (position := self.account.position(symbol)) is not None and not position.is_flat
            for symbol in marks
        ):
            return  # 这批标记价里没有一个对应当前持仓,不必跑强平检查
        await self._check_liquidation(ts)

    async def _check_liquidation(self, ts: datetime) -> None:
        outcome = liquidate(self.account, self._specs, self._marks)
        if not outcome.triggered:
            return

        self.account = outcome.account
        for event in outcome.events:
            instrument = self._instruments.get(event.symbol)
            if instrument is None:
                continue
            await self._trading_repo.record_liquidation(self.account_id, instrument.id, ts, event)
            await self._trading_repo.upsert_position(
                self.account_id, instrument.id, self.account.position(event.symbol) or flat_position(event.symbol, DEFAULT_OPENING_LEVERAGE)
            )
            # 仓位没了,挂在这个合约上的单也失去了意义——与真实交易所强平后
            # 自动撤单的行为一致。
            for item in self._pending_by_symbol.pop(event.symbol, []):
                await self._trading_repo.update_order_status(item.id, OrderStatus.CANCELED)

            await self._publish(
                "liquidation",
                {
                    "symbol": event.symbol,
                    "qty": str(event.qty),
                    "price": str(event.price),
                    "loss": str(event.loss),
                    "ts": ts.isoformat(),
                },
            )
            await self._publish_position(event.symbol)

        await self._trading_repo.set_wallet_balance(self.account_id, self.account.wallet_balance)
        await self._trading_repo.session.commit()

    # ------------------------------------------------------------------
    # 资金费结算
    # ------------------------------------------------------------------

    async def on_funding(
        self, symbol: str, rate: Decimal, mark_price: Decimal, ts: datetime
    ) -> None:
        """**结算完不在这里立刻判强平**——调用方在同一个真实时刻对全部持仓
        标的都结算过一轮之后,应当接着为每个标的调一次 `on_mark_price`。
        顺序与 Task 14 记录的陷阱同理:先扣 A 就判强平,会漏掉"算上 B 的
        资金费收入其实不会爆"这种全仓下真实存在的情形。
        """
        if self.account.position(symbol) is None:
            return
        settled_account, payment = settle_funding(self.account, symbol, rate, mark_price, ts)
        if payment is None:
            return
        instrument = self._instruments[symbol]
        inserted = await self._trading_repo.record_funding_payment(self.account_id, instrument.id, payment)
        if not inserted:
            # 这个槽位已经被别处结算过(见 `record_funding_payment` 的竞态说明)——
            # 丢弃刚算出来的账户变更,绝不能对同一笔资金费重复记账。
            return
        self.account = settled_account
        await self._trading_repo.upsert_position(
            self.account_id, instrument.id, self.account.position(symbol) or flat_position(symbol, DEFAULT_OPENING_LEVERAGE)
        )
        await self._trading_repo.set_wallet_balance(self.account_id, self.account.wallet_balance)
        await self._trading_repo.session.commit()

        await self._publish(
            "funding",
            {"symbol": symbol, "rate": str(rate), "amount": str(payment.amount), "ts": ts.isoformat()},
        )
        await self._publish_position(symbol)

    # ------------------------------------------------------------------
    # 杠杆调整(AD-5)
    # ------------------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int, ts: datetime) -> LeverageResult:
        spec = self._specs.get(symbol)
        if spec is None:
            return LeverageResult(accepted=False, rejection=f"{symbol} 缺少合约规格")

        # **这里曾经是个真实的生产 bug,不是理论风险。** `_marks` 只是内存
        # 缓存,REST 层每次请求都会重新 `create()` 一个引擎(Task 24 的
        # 无状态设计),`_marks` 因此永远是空的——逐仓调杠杆(下面
        # `kernel_set_leverage` 里那条"暂无标记价,无法调整逐仓保证金"分支)
        # 会在真实部署里对着任何逐仓账户**每次都拒绝**,不管交易所行情有
        # 没有数据。`positions()`/`preview_order`/`place_order` 都已经用
        # `_current_price` 兜底过 Redis,这里之前漏掉了同一个兜底,是在
        # 修复保证金校验的杠杆 bug、给这个方法补测试时才发现的。
        instrument = self._instruments.get(symbol)
        if instrument is not None:
            current_price = await self._current_price(instrument.exchange, symbol)
            if current_price is not None:
                self._marks[symbol] = current_price
                self._price_learned_at[symbol] = datetime.now(UTC)

        result = kernel_set_leverage(self.account, spec, symbol, leverage, self._specs, self._marks)
        if not result.accepted:
            return LeverageResult(accepted=False, rejection=result.rejection)

        self.account = result.account
        if result.change is not None:
            instrument = self._instruments[symbol]
            await self._trading_repo.record_leverage_change(
                self.account_id,
                instrument.id,
                ts,
                result.change.from_leverage,
                result.change.to_leverage,
            )
            position = self.account.position(symbol)
            if position is not None:
                await self._trading_repo.upsert_position(self.account_id, instrument.id, position)
            await self._trading_repo.session.commit()
            await self._publish_position(symbol)
        return LeverageResult(accepted=True)

    # ------------------------------------------------------------------
    # 资源释放
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """no-op——模拟盘引擎不持有任何需要显式释放的网络连接(`_redis`
        是应用级共享客户端,不归这个引擎所有)。存在的唯一意义是让
        `app/api/paper.py` 能用同一段"用完就 close()"的调用代码无差别
        对待 `PaperTradingEngine`/`LiveTradingEngine`(后者是真的持有
        ccxt 的网络连接,不 close 会泄漏)。
        """

    async def refresh_account(self) -> None:
        """no-op(实盘 Phase 4)——`.account` 从 `create()` 起就已经在内存里
        维护好了,不需要单独刷新。存在的唯一意义与 `close()` 相同:让
        `app.services.auto_trading.run_auto_trading_tick` 能对
        `PaperTradingEngine`/`LiveTradingEngine` 用同一行调用代码,不必按
        类型分支——后者的 `.account` 是每次调用时现查交易所得到的快照,
        必须显式刷新一次才能用。
        """
