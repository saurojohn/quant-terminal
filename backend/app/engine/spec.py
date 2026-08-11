"""合约规格在内核中的**数据快照**。

内核不认识交易所,也不持有适配器引用——它只拿到这样一份不可变的数据。
这是 AD-1(内核纯函数)与 AD-2(内核零交易所耦合)的落地方式:适配器
在边界上把交易所差异抹平成 `InstrumentSpec`,内核之内不存在"哪家交易所"
这个概念。

由此带来的一个约束值得说明:**内核不会自己去查维持保证金档位**。档位作为
数据随 spec 传入,内核用 `app/domain/margin.py` 的纯函数算。若档位缺失,
内核会明确报错而不是假设为 0——后者会让强平判定完全失效。
"""

from dataclasses import dataclass
from decimal import Decimal

from app.domain.instruments import Instrument, MarginTier


@dataclass(frozen=True)
class InstrumentSpec:
    """撮合内核所需的合约规格,全部为不可变数据。"""

    symbol: str
    contract_size: Decimal
    """合约乘数:一张合约对应多少标的。

    **名义价值的计算里不用它**——见 `position.notional` 的说明。数量一律以
    标的数量计,张数换算在适配器边界就完成了。这里保留乘数是给两处用的:
    与交易所交换订单时的张数换算,以及下单前的数量精度校验。
    """

    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    """最小名义价值。为 0 表示该交易所没有这项约束。"""

    max_leverage: int
    margin_tiers: tuple[MarginTier, ...]
    funding_interval_hours: int
    maker_fee: Decimal
    """maker 费率。**可以为负**(返佣),不要假设非负。"""

    taker_fee: Decimal

    liquidation_fee_rate: Decimal = Decimal(0)
    """强平时交易所额外预留的平仓手续费率。**默认 0 = 不预留**。

    经济含义:强平的平仓成交本身要付手续费,所以交易所必须在权益跌到"恰好等于
    维持保证金"**之前**动手——否则平完仓连手续费都付不出。触发线因此实际是
    `维持保证金 + 费率 × 名义价值`,破产价也相应提前。

    **两家交易所在这一点上不一致**,所以它是随 spec 传入的**数据**而非内核常数
    (AD-2):其中一家的帮助中心把 0.075% 的清算费率写进了破产价公式
    (`/(1 − 费率)`),另一家公布的强平价公式里没有这一项(哪家是哪家、原始出处
    见 `tasks/todo.md`——按 AD-2,内核里不出现交易所名)。默认 0 保持"不预留"
    的既有行为,改成非零只需改这一个数,求解逻辑不动。

    ⚠️ **这个默认值尚未经官网计算器核实**,是 Checkpoint 3 唯一悬而未决的一项
    (取值的判别数据见 `tasks/todo.md`)。

    另有 `funding_schedule(offset_seconds=)` 的同款先例:字段先留出来、默认值
    锁在测试里,等实测确认后改数据而不是改逻辑。
    """

    @classmethod
    def from_instrument(
        cls,
        instrument: Instrument,
        tiers: tuple[MarginTier, ...],
        maker_fee: Decimal,
        taker_fee: Decimal,
        liquidation_fee_rate: Decimal = Decimal(0),
    ) -> "InstrumentSpec":
        """由适配器产出的 `Instrument` + 档位 + 费率组装。

        档位与费率单独传入而非从 `Instrument` 读取:两者都需要额外的 API 调用
        (档位走独立端点、费率随账户等级变化),不适合塞进合约元数据里。
        """
        return cls(
            symbol=instrument.symbol,
            contract_size=instrument.contract_size,
            tick_size=instrument.tick_size,
            qty_step=instrument.qty_step,
            min_qty=instrument.min_qty,
            min_notional=instrument.min_notional,
            max_leverage=instrument.max_leverage,
            margin_tiers=tiers,
            funding_interval_hours=instrument.funding_interval_hours,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            liquidation_fee_rate=liquidation_fee_rate,
        )
