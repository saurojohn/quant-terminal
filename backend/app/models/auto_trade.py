"""模拟盘实时自动调仓的配置与审计流水(Phase D)。

`AutoTradeConfig` 与 `accounts` 1:1(`account_id` 主键,没有独立自增 id),
没有 `user_id`——归属经 `account_id` 外键间接推导,与 `MLModelResult` 同一
个设计。`AutoTradeRun` 是每次 tick 一行的审计流水,理由见 `app/services/
auto_trading.py` 模块文档字符串:自动化执行不留痕就是审计黑洞。
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

RATE = Numeric(14, 10)
LEVERAGE = Numeric(8, 4)
NOTIONAL = Numeric(20, 8)
PARTICIPATION = Numeric(10, 6)
"""参与率:比例而非百分数(0.1 = 10%)。"""
"""金额精度,不是比率——`RATE` 只留 4 位整数部分,装不下名义价值这种量级
的数字(与 `app/models/account.py::MONEY` 同一个精度诉求,这里不共享
那个常量只是因为两个模型文件从建立起就各自定义自己的列类型,不是刻意
分裂)。"""
"""与 `RotationStrategy.leverage: Decimal` 同一个精度诉求——这是"目标组合
杠杆"(可以是 1.5 这样的小数),不是 `Position.leverage`/`Instrument.
max_leverage` 那种交易所整数杠杆挡位,两者概念不同,不能共用 `Integer`。
"""


class AutoTradeConfig(Base):
    __tablename__ = "auto_trade_configs"

    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    model_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("ml_models.id", ondelete="CASCADE"), nullable=False
    )
    universe_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("universes.id", ondelete="CASCADE"), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    """默认关闭——自动化执行必须逐账户显式开启,不能因为建了一行配置就
    生效。"""

    top_n: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=3)
    allow_short: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    leverage_cap: Mapped[Decimal] = mapped_column(LEVERAGE, nullable=False, default=Decimal(1))
    """目标组合杠杆的**上限**,由账户配置给死——模型只产出打分用于排名/
    选股,永远不能决定这个数字,这是安全阀设计里最硬的一条。"""

    interval: Mapped[str] = mapped_column(String(8), nullable=False, default="1h")
    min_rebalance_interval_minutes: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=60
    )
    margin_buffer: Mapped[Decimal] = mapped_column(
        RATE, nullable=False, default=Decimal("0.10")
    )
    min_weight_change: Mapped[Decimal] = mapped_column(
        RATE, nullable=False, default=Decimal("0.005")
    )
    maker_offset_bps: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)
    """挂单调仓的偏移基点。`None`(默认)= 市价单,与这个字段加入之前一样。

    给了数值就改下 post-only 限价单,挂在标记价 ± 该基点数处。省下的是
    taker 与 maker 的费差(账户实测 maker 是**返佣** -0.0001、taker +0.00075),
    代价是**可能不成交**——这一轮没调到目标权重,下一轮从实际持仓重新算。"""

    min_score: Mapped[Decimal | None] = mapped_column(Numeric(20, 12), nullable=True)
    """最低分门槛,`None` 表示关闭(默认)。

    分数不到这个数的名额留成现金,**不摊给够格的那几个**——三个名额里只有
    一个够格时给它 100%,等于把"机会变少了"读成了"信心变强了"。见
    `app/services/auto_trading.py::_gated_weights`。

    对多空对称:做多要求 `score >= min_score`,做空要求 `score <= -min_score`。
    """

    max_notional_per_tick: Mapped[Decimal | None] = mapped_column(NOTIONAL, nullable=True)
    """单次 tick 允许下单的目标仓位名义价值上限(实盘 Phase 4)——超过就
    整单拒绝,不做部分执行。模拟盘账户留 NULL(不强制,这套风险控制主要
    是给会动用真实资金的账户设计的);实盘账户开自动调仓时 API 层强制要求
    非空,不给默认值——理由与 `Account.maker_fee`/`taker_fee` 不给默认值
    完全一致:直接决定亏损上限的数字不该被系统替用户猜一个。
    """
    max_bar_participation: Mapped[Decimal | None] = mapped_column(PARTICIPATION, nullable=True)
    """单个标的的一笔加仓最多占该标的一根 bar 典型成交额的多少(0.1 = 10%)。
    `NULL`(默认)= 不限制,与这个字段加入之前完全一样。

    **与 `max_notional_per_tick` 不是一回事,两个都需要。** 那个看的是一次
    tick 的名义总额(这个账户一轮愿意动多少钱),这个看的是单个标的相对
    它自己的市场深度(这个市场吃不吃得下)。总额合规、单个标的却是它一小时
    全部成交额的两倍,是完全可能的——实测库里最高与最低标的的 1h 成交额
    差五个数量级。

    只约束**加仓**;减仓与平仓永远放行,见
    `app/services/liquidity_guard.py::screen`。
    """

    max_drawdown_pct: Mapped[Decimal | None] = mapped_column(RATE, nullable=True)
    """相对**历史权益高点**的回撤触发熔断的阈值(0.15 = 回撤 15%)。

    **这是现有安全阀里唯一一条"结果反馈型"的。** 另外四条
    (`leverage_cap`/`margin_buffer`/`max_notional_per_tick`/
    `min_rebalance_interval_minutes`)全是"单次 tick 的几何形状"约束,没有
    一条读取"我到底在赚还是在亏"——只要代码不报错、交易所连得上,系统就会
    一直下单,哪怕账户在过去六小时里跌掉四成。

    与 `max_notional_per_tick` 同一条规矩:可空、无默认值,实盘账户开启
    自动调仓时由 API 层强制要求非空。直接决定亏损上限的数字不该有隐式默认。
    """

    max_daily_loss_pct: Mapped[Decimal | None] = mapped_column(RATE, nullable=True)
    """滚动 24 小时内相对起点权益的亏损上限(0.10 = 跌 10%)。

    与 `max_drawdown_pct` 是**互补而非冗余**的两个量:回撤看的是"离历史最好
    的时候差多远",可能是几周里慢慢跌下来的;日亏看的是"最近一天跌得多快"。
    一个抓慢性失血,一个抓急性事故,任一条命中都熔断。
    """

    kill_switch_tripped: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    extra_params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    """逃生舱——给以后可能加的配置项预留,当前 tick 逻辑不读它。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AutoTradeRun(Base):
    """每次 tick 一行,不管这次是真的下了单、被判定"这一轮该跳过"、还是
    抛了异常触发熔断——全部留痕,不是只记成功的那些。
    """

    __tablename__ = "auto_trade_runs"
    __table_args__ = (
        # 0007 迁移就建了这个索引,但一直没同步到 ORM 元数据里——
        # 补上,让 `Base.metadata` 与真实 schema 一致(否则任何基于
        # 元数据的比对/autogenerate 都会误报"库里多了个索引")。
        Index("ix_auto_trade_runs_account_id_ts", "account_id", "ts"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    target_weights: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    achieved_weights: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    skipped: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    """`RebalancePlan.skipped` 的序列化——理由与回测的 `RebalanceOut.skipped`
    完全一致:策略以为调到了目标权重、实际没调成,不留痕这个偏差就不可见。"""

    scaled_down: Mapped[Decimal | None] = mapped_column(RATE, nullable=True)
    order_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    scores: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    """这一轮模型对**全池**每个标的打的分,不只是被选中的那几个。

    没有它,审计行只能回答"买了什么",答不出"为什么是它"——top-N 排名永远
    会挑满一个组合,哪怕模型对全池都毫无信心。落选的那些分同样要留,不然
    看不出第 4 名和第 3 名到底差了多少。

    为 `None` 表示这一轮压根没走到打分那一步(标的池为空/模型加载失败/
    熔断),与"打了分但全是 0"是两回事。"""

    model_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """打出这批分的模型。`AutoTradeConfig.model_id` 随时可改,不在这里存一份
    的话,改完之后所有历史审计行就说不清当初是哪个模型的判断了。

    **故意不建外键**:审计流水不该因为模型被删就跟着消失。"""

    data_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    """这一轮打分实际用到的最新那根 K 线的时刻(`_common_as_of` 的结果)。

    **`ts` 是"这一轮什么时候跑的",这一列是"它看到的世界停在什么时候"——
    两者之间的差就是决策依据有多旧。** 没有它,审计行答不出"这一轮的判断
    是基于实时行情还是一份冻结的快照",而这恰恰是自动交易里最要命的那个
    问题:行情停更时打分照样算得出来、订单照样下得出去,全程零异常。

    实测里正是缺了这一列而查不下去:K 线冻结在 07:00 之后,陈旧检查把大多数
    轮次正确拦下,却有三轮通过并走完了完整打分(四轮 `scores` 逐字节相同,
    证明用的是同一份冻结数据),而事后无从判定那几轮当时看到的 `as_of`。

    **成功与跳过都写**——跳过时它恰恰就是跳过的原因本身。为 `None` 表示这一轮
    还没拿到任何行情就结束了(标的池为空、模型加载失败),或是这一列存在
    之前的历史行。"""

    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    """非空时表示这次 tick 是"预期内跳过"(标的池为空/模型不可用/还没到
    调仓间隔)或触发熔断的那次失败——两者的区分不落在这一行,落在
    `AutoTradeConfig.kill_switch_tripped` 是否被这次连带置位。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
