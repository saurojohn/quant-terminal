"""Gate.io 原生适配器。本项目的**主交易所**。

CCXT 负责 HTTP 传输与主动限频,但**所有精度敏感的字段都从 Gate.io 的原始
响应解析**,不使用 CCXT 的归一化值。已实测确认 `market["info"]` 与官方
`/api/v4/futures/usdt/contracts` 的响应逐字段一致(53 个字段完全相同,唯一
的差异是两次调用之间跳动的实时行情),所以这不是"绕过官方文档",而是用
CCXT 当传输层、拿原始 payload 自己解析。

**为什么不能直接用 CCXT 的归一化值** —— 三处实测证据:

1. **`X-Gate-Size-Decimal` 请求头**。Gate.io 正在把张数字段从整数迁移到小数,
   不发这个头,小数张合约的 `order_size_min` 会被**截断成整数 0**。ETH/SOL/
   XRP/TRX/PEPE 等 15 个主力合约都受影响(实测:ETH 带头返回 "0.1",不带头
   返回 0)。CCXT 不发这个头。
2. **CCXT 完全不解析 `enable_decimal`**(全仓库仅在一段示例注释里出现过),
   因此它对全部 889 个合约都报 `precision.amount = 1.0`。对那 15 个小数张
   合约,这个值**粗了 10 倍**。
3. **费率有两套值**。CCXT 统一层的 `maker`/`taker` 是交易所级别的默认档位,
   合约自身的 `maker_fee_rate`/`taker_fee_rate` 才是该合约实际适用的费率
   (BTC_USDT 实测:0.0002/0.0005 与 −0.0001/0.00075,maker 侧甚至符号相反)。
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import ccxt

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument, MarginTier
from app.domain.market_data import MarkPrice, OpenInterestPoint
from app.exchanges.base import ExchangeOrderAck
from app.exchanges.ccxt_adapter import CcxtAdapter, ms_to_datetime, to_decimal
from app.exchanges.retention import (
    DataKind,
    RetentionWindow,
    points_limited_window,
)
from app.exchanges.retry import RetryPolicy, with_retry

SIZE_DECIMAL_HEADER = {"X-Gate-Size-Decimal": "1"}
"""告诉 Gate.io 用小数字符串返回张数字段。不发这个头,小数张合约的
`order_size_min` 会被静默截断成整数 0——是截断而非报错,所以格外危险。"""

SETTLE = "usdt"
"""本期只做 USDT 本位线性永续(见 DESIGN.md §1)。"""

MAX_HISTORY_DAYS = 180
"""资金费率与持仓量的可回溯天数(实测)。超出会报
`from time exceeds 180-day limit`。"""

MAX_CANDLE_POINTS = 10_000
"""K 线的"最近 N 根"上限(实测)。超出会报 `Candlestick too long ago`。
折算成时长随周期变化:1h 约 416 天,1d 约 27 年。"""

EXCHANGE_NAME = "gateio"
"""本系统内部的稳定交易所标识。

**刻意与 CCXT 的交易所 id 解耦**:CCXT 用的是 `gate`(不是 `gateio`),
Binance USDM 用的是 `binanceusdm`。那是第三方库的内部命名,不该泄漏到
数据库的 `instruments.exchange` 列和 CLI 参数里——否则换掉 CCXT 就要迁移数据。
"""


class GateioAdapter(CcxtAdapter):
    """Gate.io 原生适配器。

    继承 CcxtAdapter 复用传输层与非精度敏感的数据拉取(K线/资金费/持仓量,
    那些方法已经通过 `contract_size` 正确处理了张数换算),但覆盖全部合约
    规格与保证金档位的解析。
    """

    _exchange_client_order_id_prefix = "t-"

    def __init__(self, *, retry_policy: RetryPolicy | None = None, exchange: Any = None) -> None:
        super().__init__("gate", retry_policy=retry_policy, exchange=exchange)
        # 对外用稳定短名,不暴露 CCXT 的内部 id。
        self.name = EXCHANGE_NAME
        if exchange is None:
            # ccxt 会把自定义头合并进它自己的 headers,不会覆盖 X-Gate-Channel-Id。
            self._exchange.headers = {**self._exchange.headers, **SIZE_DECIMAL_HEADER}

    @classmethod
    def authenticated(
        cls,
        *,
        api_key: str,
        api_secret: str,
        testnet: bool = False,
        passphrase: str | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> "GateioAdapter":
        """用真实凭据构造(实盘 Phase 1)。见 `CcxtAdapter._apply_credentials`
        为什么这个 classmethod 要在具体子类上各自定义一份薄封装。"""
        adapter = cls(retry_policy=retry_policy)
        adapter._apply_credentials(
            api_key=api_key, api_secret=api_secret, testnet=testnet, passphrase=passphrase
        )
        return adapter

    def _balance_params(self) -> dict[str, Any]:
        """Gate.io 的 `fetchBalance`/`fetchPositions` 默认查的是现货钱包——
        必须带 `settle` 才会查到合约钱包(与 `fetch_margin_tiers`/
        `fetch_open_interest_history` 等原生端点一直要求 `settle` 参数
        同一个原因)。`type=swap` 是双保险,避免 ccxt 某个版本在缺
        `settle` 时的默认钱包判断变化。"""
        return {"settle": SETTLE, "type": "swap"}

    async def _prepare_watch(self) -> None:
        """**合约私有频道要求先有用户 uid**(ccxt.pro:`gate requires uid to
        subscribe`)。uid 不属于必填凭据,要自己用 REST 查出来再设上。没有这一步,
        指定了合约市场之后订阅直接抛 `ArgumentsRequired`——`live_fill_listener`
        的监督循环会不停重连失败。"""
        if getattr(self._pro, "uid", None):
            return
        # 用合约账户接口里的 `user` 字段,不用 `GET /account/detail`:后者要求 Key 另有
        # "账户"读取权限(实测:只勾了合约权限的 Key 会得到 FORBIDDEN),而这里只需要
        # 下单本来就必须有的合约权限。
        account = await with_retry(
            lambda: self._exchange.privateFuturesGetSettleAccounts({"settle": SETTLE}),
            self._retry_policy,
        )
        uid = str(account["user"])
        self._pro.uid = uid
        self._exchange.uid = uid

    def _watch_params(self) -> dict[str, Any]:
        """**WebSocket 订阅必须显式指定合约市场。** 不指定市场时 ccxt.pro 的
        `watchOrders`/`watchMyTrades` 按默认类型(现货)订阅 `spot.usertrades`——
        连接是通的、心跳是绿的,却永远收不到合约订单和成交(2026-10 在测试网实测:
        下一笔真实市价单,`watch_my_trades` 一条都没收到)。`live_fill_listener`
        于是整个失效,而它的健康检查只看订阅任务在不在跑。与 `_balance_params`
        同一个"ccxt 默认钱包/市场在 Gate.io 上不对"的问题。"""
        return {"type": "swap"}

    def _to_exchange_amount(self, symbol: str, qty: Decimal) -> Decimal:
        """Gate.io 的 `create_order` 要的是**合约张数**,不是标的数量——
        与 `to_contracts()` 已经承担的换算是同一个规则(见 `base.py::
        AuthenticatedExchangeAdapter.place_order` 与本文件模块文档字符串:
        这是全项目第四处"CCXT 通用层默认值在 Gate.io 上不对"的实测证据,
        这里是下单场景,前三处是行情/余额/持仓查询)。"""
        return self.to_contracts(symbol, qty)

    async def fetch_order_by_client_id(
        self, symbol: str, client_order_id: str
    ) -> ExchangeOrderAck | None:
        """覆盖 `CcxtAdapter` 的通用实现——那个实现调 `fetch_orders()`,而
        Gate.io 的 ccxt 后端**根本不支持这个方法**(`ex.has["fetchOrders"]`
        为 `None`,真调用抛 `ccxt.NotSupported`)。

        **直接按 id 查单笔订单,不扫列表。** Gate.io 的
        `GET /futures/{settle}/orders/{order_id}` 接受自定义 id(带 `t-` 前缀的
        `text`),对未完结、已成交、已撤销的订单都能查到(2026-10 在测试网实测)。
        原先的做法是先扫 `fetchOpenOrders` 再扫 `fetchClosedOrders`,有两个洞:
        只看最近 50 条;更要命的是 **Gate.io 的已完结列表只有成交过的订单,
        没成交就被撤销/过期的单(比如没吃到量的 IOC 市价单)根本不在里面**——
        于是它们被当成"交易所没见过这笔单",`_resolve_ambiguous_submission`
        据此"安全重试",而第一笔其实已经提交过。

        订单不存在时 Gate.io 返回 `ORDER_NOT_FOUND`(ccxt 抛 `OrderNotFound`),
        这是"确认没提交过"的确定答案,返回 `None`。
        """
        order_id = self._to_exchange_client_order_id(client_order_id)
        try:
            raw = await with_retry(
                lambda: self._exchange.fetch_order(order_id, symbol, self._balance_params()),
                self._retry_policy,
            )
        except ccxt.OrderNotFound:
            return None
        return self._to_order_ack(symbol, raw)

    @staticmethod
    def _to_exchange_client_order_id(client_order_id: str) -> str:
        """与 ccxt `gate.createOrder` 同一条规则:不以 't' 开头就补 `t-`。"""
        return client_order_id if client_order_id[:1] == "t" else "t-" + client_order_id

    # ------------------------------------------------------------------
    # 合约规格 —— 全部从原始 payload 解析
    # ------------------------------------------------------------------

    def _market_to_instrument(self, symbol: str, market: dict[str, Any]) -> Instrument:
        info = market.get("info") or {}
        contract_size = to_decimal(info["quanto_multiplier"])

        # order_size_min 以**张**计。小数张合约为 "0.1",整数张合约为 "1"。
        min_size_contracts = to_decimal(info["order_size_min"])

        # 张数步长:Gate.io 没有单独的 step 字段。小数张合约的最小下单量就是
        # 其步长(实测 15 个小数张合约的 order_size_min 全为 0.1),整数张合约
        # 步长为 1。这是从 API 行为推断的,而非文档明文规定——若模拟盘下单
        # 出现精度类拒单,这里是第一个要查的地方(Task 24 会实际校验)。
        step_contracts = min_size_contracts if info.get("enable_decimal") else Decimal(1)

        return Instrument(
            id=0,  # 由持久化层分配
            exchange=self.name,
            symbol=symbol,
            raw_symbol=info["name"],
            contract_type=ContractType.LINEAR_PERP,
            base=str(market.get("base") or ""),
            quote=str(market.get("quote") or ""),
            settle=str(market.get("settle") or ""),
            tick_size=to_decimal(info["order_price_round"]),
            # 对外一律以标的数量表达,张数换算收口在适配器内。
            qty_step=step_contracts * contract_size,
            min_qty=min_size_contracts * contract_size,
            # Gate.io 没有独立的最小名义价值约束,真正起作用的是 min_qty。
            min_notional=Decimal(0),
            contract_size=contract_size,
            max_leverage=int(to_decimal(info["leverage_max"])),
            margin_model=MarginModel.RISK_LIMIT,
            margin_tiers=[],  # 按需经 fetch_margin_tiers 填充
            funding_interval_hours=self._funding_interval_hours(market),
            status=self._instrument_status(info),
            listed_at=self._listed_at(info),
            delisted_at=None,
        )

    @staticmethod
    def _funding_interval_hours(market: dict[str, Any]) -> int:
        """`funding_interval` 以秒计,按合约读取。

        实测 889 个线性永续中 342 个(38%)不是 8 小时——339 个 4h、3 个 1h。
        硬编码 8 会让接近四成的合约资金费成本算错。
        """
        info = market.get("info") or {}
        seconds = int(to_decimal(info["funding_interval"]))
        return max(seconds // 3600, 1)

    @staticmethod
    def _instrument_status(info: dict[str, Any]) -> InstrumentStatus:
        """`in_delisting` 优先于 `status`:合约进入下架流程时 status 仍是
        "trading",但它已经不该被纳入新的标的池。"""
        if info.get("in_delisting"):
            return InstrumentStatus.DELISTED
        return (
            InstrumentStatus.TRADING
            if info.get("status") == "trading"
            else InstrumentStatus.DELISTED
        )

    @staticmethod
    def _listed_at(info: dict[str, Any]) -> datetime:
        """上市时间取 `launch_time`(实际开放交易)而非 `create_time`(合约创建),
        两者可能相差数小时——point-in-time 标的池关心的是能否交易。"""
        seconds = int(to_decimal(info.get("launch_time") or info.get("create_time") or 0))
        return datetime.fromtimestamp(seconds, tz=UTC)

    # ------------------------------------------------------------------
    # 保证金档位 —— 走官方 risk_limit_tiers 端点
    # ------------------------------------------------------------------

    async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]:
        """从官方 `/futures/{settle}/risk_limit_tiers` 读取档位。

        相比 CCXT 的 `fetch_market_leverage_tiers`,这里有两点更可靠:

        1. **速算额是直读而非推导**。CCXT 的统一档位结构不含 `deduction`,
           通用适配器只能靠连续性推导(推导已验证正确,但直读更直接)。
        2. **保留字符串精度**。原始 payload 里 `deduction`/`maintenance_rate`
           都是字符串,CCXT 会转成 float 再转回来,平白经过一次二进制浮点。

        `risk_limit` 是该档的名义价值**上限**;下限是前一档的上限(首档为 0)。
        """
        raw_symbol = self.to_raw_symbol(symbol)
        rows = await with_retry(
            lambda: self._exchange.public_futures_get_settle_risk_limit_tiers(
                {"settle": SETTLE, "contract": raw_symbol}
            ),
            self._retry_policy,
        )

        tiers: list[MarginTier] = []
        floor = Decimal(0)
        for row in sorted(rows, key=lambda r: int(r["tier"])):
            cap = to_decimal(row["risk_limit"])
            tiers.append(
                MarginTier(
                    notional_floor=floor,
                    notional_cap=cap,
                    maintenance_margin_rate=to_decimal(row["maintenance_rate"]),
                    maintenance_amount=to_decimal(row["deduction"]),
                    max_leverage=int(to_decimal(row["leverage_max"])),
                )
            )
            floor = cap

        self._margin_tiers[symbol] = tiers
        return tiers

    # ------------------------------------------------------------------
    # 实时标记价 —— 绕开 Gate.io 不支持 watchMarkPrice
    # ------------------------------------------------------------------

    async def watch_mark_price(
        self, symbols: list[str]
    ) -> AsyncIterator[tuple[str, MarkPrice]]:
        """从 ticker 流中提取标记价。

        **Gate.io 不支持 `watchMarkPrice`**——ccxt.pro 上该方法存在但会抛
        `NotSupported: gate watchMarkPrice() is not supported yet`(已实测)。
        Binance 则原生支持。

        好在 Gate.io 的合约 ticker 频道本身就携带 `mark_price` 与 `index_price`
        (CCXT 已归一化为 `markPrice`/`indexPrice`),所以订阅 ticker 即可拿到。
        这正是适配器层存在的意义:能力是有的,只是在协议假设之外的方法上,
        差异在这里吸收,协议保持干净。

        标记价不能用最新成交价替代——强平判定与未实现盈亏都以它为准
        (DESIGN.md §4.2),交易所用标记价正是为了防插针爆仓。
        """
        while True:
            tickers = await self._pro.watch_tickers(symbols)
            for symbol, row in tickers.items():
                mark = row.get("markPrice")
                if mark is None:
                    continue
                yield (
                    str(symbol),
                    MarkPrice(
                        ts=ms_to_datetime(row["timestamp"]),
                        mark_price=to_decimal(mark),
                        index_price=(
                            to_decimal(row["indexPrice"])
                            if row.get("indexPrice") is not None
                            else None
                        ),
                    ),
                )

    # ------------------------------------------------------------------
    # 数据保留期 —— 实测边界
    # ------------------------------------------------------------------

    def retention(self, kind: DataKind, interval: str | None = None) -> RetentionWindow:
        """Gate.io 的保留期,全部经实测确认(Task 6)。

        这些限制**直接决定了本项目的回测窗口上限**(见 DESIGN.md §1
        「数据可得性硬边界」),尤其资金费率的 180 天——资金费往往是永续
        策略盈亏的主导项,缺了它的回测是不可信的。
        """
        if kind in (DataKind.FUNDING_RATE, DataKind.OPEN_INTEREST):
            return RetentionWindow(
                limit=timedelta(days=MAX_HISTORY_DAYS),
                reason=f"Gate.io 限制 {MAX_HISTORY_DAYS} 天(from time exceeds 180-day limit)",
            )
        # K 线是"最近 N 根"限制,可回溯时长随周期变化:1h 约 416 天,1d 约 27 年。
        return points_limited_window(
            interval or "1h",
            MAX_CANDLE_POINTS,
            f"Gate.io 限制最近 {MAX_CANDLE_POINTS} 根(Candlestick too long ago)",
        )

    # ------------------------------------------------------------------
    # 持仓量 —— 绕开 CCXT 的单位 bug
    # ------------------------------------------------------------------

    async def fetch_open_interest_history(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[OpenInterestPoint]:
        """走原始 `contract_stats` 端点。

        **绕开 CCXT 的一个单位 bug**:`ccxt/gate.py` 里写的是
        `request['from'] = since`,把**毫秒**直接塞给了 Gate.io 要求**秒**的
        `from` 参数。Gate.io 于是把它当成遥远未来的时间戳,**静默返回空列表**
        ——不报错。实测:带 since 返回 0 条,原始端点带正确的秒级 from 返回正常。

        这是本项目在 Gate.io 上发现的第三处 CCXT 归一化缺陷(另两处是
        `X-Gate-Size-Decimal` 与 `enable_decimal`),也是最隐蔽的一处:
        前两处会让数值错得离谱,这一处让数据干脆消失,而回填任务会以为
        "这个合约就是没有持仓量数据"。
        """
        params: dict[str, Any] = {
            "settle": SETTLE,
            "contract": self.to_raw_symbol(symbol),
            "interval": interval,
        }
        if limit is not None:
            params["limit"] = limit
        if since is not None:
            params["from"] = int(since.timestamp())  # 秒,不是毫秒
        if until is not None:
            # 与 `from` 同样是**秒**。回填层在探测到"交易所跳过了窗口开头"
            # 时会用它收窄窗口;Gate.io 本身返回的是最旧一段,走不到那条
            # 分支,但签名必须对齐——协议要求四个历史端点都能接受右端。
            params["to"] = int(until.timestamp())

        rows = await with_retry(
            lambda: self._exchange.public_futures_get_settle_contract_stats(params),
            self._retry_policy,
        )
        contract_size = self._contract_size(symbol)
        return [
            OpenInterestPoint(
                ts=datetime.fromtimestamp(int(to_decimal(row["time"])), tz=UTC),
                # open_interest 以**张**计,与 K 线 volume 同理。
                oi=to_decimal(row["open_interest"]) * contract_size,
                oi_value=(
                    None
                    if row.get("open_interest_usd") is None
                    else to_decimal(row["open_interest_usd"])
                ),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # 费率
    # ------------------------------------------------------------------

    def fee_rates(self, symbol: str) -> tuple[Decimal, Decimal]:
        """返回 (maker, taker),取合约自身的费率而非 CCXT 的交易所级默认值。

        实测 BTC_USDT:合约费率 maker=−0.0001(返佣)/ taker=0.00075,
        CCXT 统一层报 0.0002 / 0.0005。maker 侧连符号都不同——用错会让
        高换手策略的回测成本出现系统性偏差。
        """
        info = self._exchange.market(symbol)["info"]
        return to_decimal(info["maker_fee_rate"]), to_decimal(info["taker_fee_rate"])
