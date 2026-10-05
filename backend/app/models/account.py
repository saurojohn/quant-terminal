"""账户与交易表。回测与模拟盘共用同一套结构(由 accounts.mode 区分,见 AD-1)。"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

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
from app.models.base import Base, str_enum_column

PRICE = Numeric(24, 8)
QTY = Numeric(32, 12)
"""持仓/成交数量用更高精度:合约乘数可能很细(如 0.0001),避免累计误差。"""
MONEY = Numeric(32, 8)
RATE = Numeric(14, 10)


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        # 删用户时的 ON DELETE CASCADE + `list_accounts` 按 user_id 过滤。
        Index("ix_accounts_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    mode: Mapped[AccountMode] = mapped_column(
        str_enum_column(AccountMode, "account_mode"), nullable=False
    )
    exchange: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """`AccountMode.LIVE` 账户必填("gateio"/"binance",见 `app.exchanges.
    gateio.EXCHANGE_NAME`/`app.exchanges.binance.EXCHANGE_NAME`)、其余模式
    留空——一把实盘 API Key 物理上只能对一家交易所下单,不像模拟盘账户
    可以同时持有两家的仓位,这里不建外键/枚举约束,是因为交易所标识在
    这个项目里一直是字符串字面量(`Instrument.exchange` 同样如此),不是
    独立的查找表。"""

    name: Mapped[str] = mapped_column(String(128), nullable=False)
    settle_currency: Mapped[str] = mapped_column(String(16), nullable=False)
    wallet_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    margin_mode: Mapped[MarginMode] = mapped_column(
        str_enum_column(MarginMode, "margin_mode"), nullable=False
    )
    position_mode: Mapped[PositionMode] = mapped_column(
        str_enum_column(PositionMode, "position_mode"), nullable=False
    )
    maker_fee: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    taker_fee: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    """两者都不给默认值——手续费是交易所/账户等级特有的,建账户时必须显式
    给出(Task 21 在 `FeeConfigIn` 定的同一条规矩)。"""

    spread_bps: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)
    """模拟盘撮合时按这个基点数收半价差。`NULL`(默认)= 不收,与这个字段
    加入之前完全一样。

    **模拟盘此前完全不计价差**:成交按实时价原样撮合,同一瞬间市价买与市价
    卖拿到同一个价格。叠加 maker 返佣,一次 POST_ONLY 双边挂单往返是**净收入**
    ——10 万名义净赚 20 USDT,什么都不做也能赚钱。而挂单调仓正跑在这条路径上。

    **这只补上了价差,补不上队列位置。** 现实里挂单要排队,通常是在价格
    **穿过**你的时候才成交(也就是被扫单),那部分逆向选择成本 bar/tick 级
    模拟都给不了。所以开着它也只是"没那么乐观",不是"真实"。
    """

    fill_requires_trade_through: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    """挂单要**穿过**挂单价才算成交,而不是**触及**即成交。默认 `False`
    = 与这个字段加入之前逐字节等价。

    **它和 `spread_bps` 是互补的两半。** 价差只作用在吃单上,挂单成交仍按
    挂单价——所以光有价差,maker 双边往返在返佣账户上依然是净收入。挂单那
    部分的真实成本来自队列位置与逆向选择:关着的时候,一笔恰好等于你挂单价
    的成交就让你成交,等于假设你排在队首且没有竞争者。

    与 `BacktestConfig.fill_requires_trade_through` 必须同进同退,否则回测与
    模拟盘会对同一件事给出不同答案。
    """

    liquidation_fee_rate: Mapped[Decimal] = mapped_column(RATE, nullable=False, default=Decimal(0))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ExchangeCredential(Base):
    """实盘账户的交易所 API 凭据,与 `accounts` 1:1(`account_id` 主键,没有
    独立自增 id)——与 `AutoTradeConfig` 同一个"1:1 详情表"模式
    (`app/models/auto_trade.py`)。

    两个 `_encrypted` 字段存的是 `app.auth.credential_crypto.encrypt_secret`
    产出的 Fernet 密文,不是明文——这张表不该单独出现在任何"选出所有列"
    的查询里,读取路径必须显式调用 `decrypt_secret`。
    """

    __tablename__ = "exchange_credentials"

    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    api_key_encrypted: Mapped[str] = mapped_column(String(512), nullable=False)
    api_secret_encrypted: Mapped[str] = mapped_column(String(512), nullable=False)
    api_passphrase_encrypted: Mapped[str | None] = mapped_column(String(512), nullable=True)
    """签名的**第三个要素**,只有部分交易所要求(本项目四家里只有 OKX)。

    可空是本质而非偷懒:Gate.io/Binance/Bybit 的 API Key 压根没有这个字段,
    给它们塞一个空串会让"这家不需要"和"用户忘了填"变得无法区分。与另外两个
    `_encrypted` 字段一样存 Fernet 密文,读取路径必须显式 `decrypt_secret`。
    """
    is_testnet: Mapped[bool] = mapped_column(Boolean, nullable=False)
    """没有默认值——是否测试网直接决定这把凭据能不能被拿去下真实资金的
    单,必须由调用方每次显式给出,不能猜(与 `Account.maker_fee`/`taker_fee`
    "手续费不该猜"同一个理由)。Phase 2/3 下单与 WebSocket 监听都要读这一列
    来决定是否 `set_sandbox_mode`——错了要么打不通测试网,要么最坏情况是
    把测试网凭据误当成主网发真实请求(或反过来)。"""

    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    """这把凭据最近一次被确认能正常连上交易所的时间(实盘 Phase 4)——
    `POST /api/live-accounts/{id}/test-connection` 成功时更新(用户主动
    确认),`app/worker.py::_sweep_live_reconciliation` 每轮对账成功时也会
    更新(系统自动探测,等价于一次免费的健康检查)。`_run_auto_trading`
    据此做实盘账户的 tick 前置检查:这个时间戳过期就直接熔断,不再往下跑
    ——不能让自动调仓在"上一次已知这把 Key 还能用"是好几天前的情况下继续
    对着一个可能已经失效的连接空转。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Position(Base):
    """单向模式下同一账户+合约只有一条净持仓记录。"""

    __tablename__ = "positions"
    __table_args__ = (
        # 删合约时的 ON DELETE CASCADE(主键前缀是 account_id,帮不上这一列)。
        Index("ix_positions_instrument_id", "instrument_id"),
    )

    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    side: Mapped[PositionSide] = mapped_column(
        str_enum_column(PositionSide, "position_side"), nullable=False
    )
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    leverage: Mapped[int] = mapped_column(Integer, nullable=False)
    """可随时调整(AD-5),调整需经安全校验。"""

    isolated_margin: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    realized_pnl: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    cum_funding: Mapped[Decimal] = mapped_column(MONEY, nullable=False)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("account_id", "client_order_id", name="uq_orders_account_client_order_id"),
        UniqueConstraint(
            "account_id", "exchange_order_id", name="uq_orders_account_exchange_order_id"
        ),
        # `list_orders` 是 WHERE account_id ORDER BY created_at DESC LIMIT——
        # 上面的唯一索引只帮得上过滤那一半,排序键必须也在索引里才能免掉
        # 排序(见 0012 迁移的说明)。
        Index("ix_orders_account_id_created_at", "account_id", "created_at"),
        Index("ix_orders_instrument_id", "instrument_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    side: Mapped[OrderSide] = mapped_column(str_enum_column(OrderSide, "order_side"), nullable=False)
    type: Mapped[OrderType] = mapped_column(str_enum_column(OrderType, "order_type"), nullable=False)
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price: Mapped[Decimal | None] = mapped_column(PRICE, nullable=True)
    stop_price: Mapped[Decimal | None] = mapped_column(PRICE, nullable=True)
    reduce_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    time_in_force: Mapped[TimeInForce] = mapped_column(
        str_enum_column(TimeInForce, "time_in_force"), nullable=False
    )
    status: Mapped[OrderStatus] = mapped_column(
        str_enum_column(OrderStatus, "order_status"), nullable=False
    )
    client_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    """幂等键。"""

    source: Mapped[OrderSource] = mapped_column(
        str_enum_column(OrderSource, "order_source"), nullable=False,
        server_default=OrderSource.MANUAL.value,
    )
    """这张单是谁下的。挂单调仓要撤掉"上一轮自己挂的单",而**撤掉账户全部
    未完结订单会把用户手工挂的单一起撤掉**——那是在毁掉用户的意图。默认
    `manual`:不确定时选不会造成撤单的那一边。"""

    exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """实盘订单专属(Phase 2)——交易所返回的订单 id,提交成功后回填。模拟盘/
    回测订单恒为 NULL。真正的下单幂等键是上面的 `client_order_id`(提交前就
    确定、可用于查重);这一列只用于提交成功之后的交叉引用(`fetch_order`、
    WebSocket 成交事件回填本地订单)。

    **唯一约束按 `(account_id, exchange_order_id)` 限定范围**(见
    `__table_args__`),不是这一列单独全局唯一——交易所只保证订单 id 在它
    自己的订单簿里唯一,不同交易所、甚至同一交易所下的不同账户,id 空间
    互相独立,全局唯一约束会把"两个不同账户碰巧拿到同一个 id 字符串"这种
    与去重无关的情况误报成唯一键冲突。"""

    created_at_bar: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    """下单所在 bar 的时间戳,用于强制 T+1 开盘成交(AD-4)。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Fill(Base):
    __tablename__ = "fills"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "exchange_fill_id", name="uq_fills_account_exchange_fill_id"
        ),
        Index("ix_fills_account_id_ts", "account_id", "ts"),  # list_fills 的排序支撑
        Index("ix_fills_order_id", "order_id"),  # 删订单时的 ON DELETE CASCADE
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    """从 `order_id` 冗余出来的一份——Postgres 唯一约束只能建在同一张表的
    列上,`exchange_fill_id` 要按账户限定唯一范围(理由见 `Order.
    exchange_order_id`)就必须让 `account_id` 本身也在这张表上,不能只靠
    `order_id` 跳一次 join 拿到。"""
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    fee: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    fee_rate: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    is_maker: Mapped[bool] = mapped_column(Boolean, nullable=False)
    realized_pnl: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    exchange_fill_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """实盘成交专属(Phase 3)——交易所返回的成交 id。模拟盘/回测成交恒为
    NULL。WebSocket 监听与 `sweep_live_reconciliation` 对账 cron 都可能
    观测到同一笔成交,靠 `(account_id, exchange_fill_id)` 的唯一约束 +
    `on_conflict_do_nothing` 去重(与 `record_funding_payment` 已验证过的
    幂等写入模式一致),不是靠"先查一遍再决定插不插入"这种有竞态窗口的
    写法。"""


class FundingPayment(Base):
    """独立记账,不混入 Fill,便于盈亏归因。"""

    __tablename__ = "funding_payments"
    __table_args__ = (
        # 主键是 (account_id, instrument_id, funding_time)——前缀能过滤
        # account_id,但排序键中间隔了 instrument_id,拿不到有序性。
        Index("ix_funding_payments_account_id_funding_time", "account_id", "funding_time"),
        Index("ix_funding_payments_instrument_id", "instrument_id"),
    )

    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    funding_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    rate: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    position_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    mark_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    amount: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    """负数 = 支付,正数 = 收取。"""


class LeverageChange(Base):
    """杠杆变更审计记录(AD-5)。"""

    __tablename__ = "leverage_changes"
    __table_args__ = (
        # 目前只写不读,这个索引纯粹为了删账户时的 ON DELETE CASCADE。
        Index("ix_leverage_changes_account_id", "account_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    from_leverage: Mapped[int] = mapped_column(Integer, nullable=False)
    to_leverage: Mapped[int] = mapped_column(Integer, nullable=False)


class LiquidationEvent(Base):
    __tablename__ = "liquidation_events"
    __table_args__ = (
        Index("ix_liquidation_events_account_id", "account_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    loss: Mapped[Decimal] = mapped_column(PRICE, nullable=False)


class AccountEquitySnapshot(Base):
    """账户权益的时间序列(功能:回撤熔断的地基)。

    **在这张表之前,系统不记得自己昨天值多少钱。** `Account.wallet_balance`
    是原地覆盖的当前值,权益/保证金率是每次请求现算的
    `AccountSnapshot`(一个 dataclass,不落库),而 `equity_curve` 只存在于
    `backtest_results` —— 回测有净值曲线,真金白银的账户没有。

    落库的是**引擎算出来的权益**,不是交易所自报的余额:实盘引擎的
    `account_overview()` 本来就是去交易所查的,模拟盘的是按本地成交推算的,
    两者语义一致(都回答"此刻这个账户值多少"),因此可以画在同一条曲线上
    互相比较。

    `margin_ratio` 可空:实盘目前没有可靠来源(见 `live_engine.py` 里两处
    `margin_ratio=None` 的说明),NULL 表示"这一刻不知道",与 0 是完全不同的
    两件事。
    """

    __tablename__ = "account_equity_snapshots"
    __table_args__ = (
        # 同一账户同一时刻只留一条。采样点由调用方对齐到整分钟,调仓 tick
        # 与定时采样撞在一起时靠这个约束幂等吸收,不靠应用层判重——与
        # `record_funding_payment` 同一个"幂等靠数据库主键"的既有做法。
        # 这条约束的底层 btree (account_id, ts) 同时就是查询用的索引——
        # `WHERE account_id = ? AND ts >= ? ORDER BY ts` 正好吃得上,不需要
        # 再建一个同列同序的重复索引。
        UniqueConstraint("account_id", "ts", name="uq_account_equity_snapshots_account_ts"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    equity: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    wallet_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    margin_ratio: Mapped[Decimal | None] = mapped_column(RATE, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
