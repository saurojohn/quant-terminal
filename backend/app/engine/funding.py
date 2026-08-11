"""资金费结算。

**资金费往往是永续策略盈亏的主导项**,尤其是持仓周期长的组合/轮动策略——
一个年化 10% 的价格收益,可能被 20% 的资金费支出吃光。所以它在本系统里
单独记账(`Position.cum_funding`),不混进价格盈亏,让回测报告能回答
"这个策略到底靠什么赚钱"(DESIGN.md §7)。

三件实测确认的事,都与"想当然"的写法不同(实测过程与数据来源见
`tasks/todo.md` Task 14 的实测发现——按 AD-2,内核里不出现交易所名):

1. **结算周期不是固定 8 小时。** 全市场 889 个线性永续里,8h 占 61.5%、
   4h 占 38.0%、1h 占 0.4%。近四成合约不是 8h,把 8 写死会让这部分标的的
   资金费成本算成实际的一半。周期一律从 `InstrumentSpec` 读。

2. **结算时刻带 1–3 秒抖动。** 实测结算时间戳是 `00:00:01`、`00:00:02`
   这样,不是整点(450 次真实结算样本,最大偏移 3 秒)。用相等比较去匹配
   结算时刻会全部落空;本模块因此提供 `normalize_funding_time` 把时间戳
   吸附回标准槽位。

3. **历史资金费不带标记价。** 交易所的 funding 历史只有时间与费率,标记价
   必须另取。所以 `settle_funding` 要求调用方显式传入标记价,并用
   `mark_price_is_estimated` 记录它是否是降级来的(收盘价代替),以便在
   回测报告中如实标注(DESIGN.md §4.3)。
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.engine.account import Account
from app.engine.position import Position, notional
from app.engine.spec import InstrumentSpec


@dataclass(frozen=True)
class FundingPayment:
    """一次资金费结算的记录。落库到 `funding_payments`。"""

    symbol: str
    funding_time: datetime
    rate: Decimal
    position_qty: Decimal
    """结算时刻的带符号持仓量。留档是为了让每一笔都能独立复核。"""

    mark_price: Decimal
    amount: Decimal
    """**正=收到,负=支付。** 站在账户视角,与钱包余额的变动同号。"""

    mark_price_is_estimated: bool = False
    """标记价是否为降级值(用收盘价代替)。回测报告须据此标注。"""

    @property
    def is_payment(self) -> bool:
        return self.amount < 0


def funding_amount(position: Position, rate: Decimal, mark_price: Decimal) -> Decimal:
    """资金费金额 = −(带符号持仓量) × 标记价 × 费率。

    **符号规则:费率为正时多头付给空头。** 这里用带符号的 `qty` 而不是
    `|qty|` 再判方向,正是为了让这条规则自动成立:

        多头 qty>0,rate>0  →  amount<0(支付)
        空头 qty<0,rate>0  →  amount>0(收到)
        费率为负则两者反向

    四种组合各写一个分支是这类代码最常见的出错点,一个负号统一掉。

    金额按**名义价值**算,而名义价值不含合约乘数(见 `position.notional`)。
    """
    if position.is_flat:
        return Decimal(0)
    return -position.qty * mark_price * rate


def settle_funding(
    account: Account,
    symbol: str,
    rate: Decimal,
    mark_price: Decimal,
    funding_time: datetime,
    *,
    mark_price_is_estimated: bool = False,
) -> tuple[Account, FundingPayment | None]:
    """对单个合约结算一次资金费。

    资金费**直接进出钱包余额**(是已结算的现金),同时累加到仓位的
    `cum_funding` 供归因。两处都记是刻意的冗余:钱包是账户真相,
    `cum_funding` 是"这个仓位一共付了多少资金费"的答案,后者无法从
    钱包反推出来。

    无持仓返回 `(account, None)`——不产生零金额记录,否则 `funding_payments`
    会被空记录淹没,而"这个标的当时没持仓"本来就该由没有记录来表达。
    """
    position = account.position(symbol)
    if position is None or position.is_flat:
        return account, None

    amount = funding_amount(position, rate, mark_price)
    updated = replace(position, cum_funding=position.cum_funding + amount)
    new_account = replace(
        account, wallet_balance=account.wallet_balance + amount
    ).with_position(updated)

    payment = FundingPayment(
        symbol=symbol,
        funding_time=funding_time,
        rate=rate,
        position_qty=position.qty,
        mark_price=mark_price,
        amount=amount,
        mark_price_is_estimated=mark_price_is_estimated,
    )
    return new_account, payment


def settle_funding_batch(
    account: Account,
    funding_time: datetime,
    rates: Mapping[str, Decimal],
    mark_prices: Mapping[str, Decimal],
    *,
    estimated_marks: frozenset[str] = frozenset(),
) -> tuple[Account, tuple[FundingPayment, ...]]:
    """在同一时刻对多个合约结算。

    组合策略里多个标的可能共享同一个结算时刻(都是 8h 的话就都在 00:00),
    此时**必须一次性结算完再做强平判定**:先扣 A 的资金费就触发强平、
    而把 B 的资金费收入算进来其实不会爆,是全仓下真实存在的顺序陷阱。
    调用方据此负责"先 `settle_funding_batch`,后 `liquidate`"。

    按合约名排序结算,保证结果与输入字典的迭代顺序无关——可复现性。
    """
    payments: list[FundingPayment] = []
    current = account
    for symbol in sorted(rates):
        if symbol not in mark_prices or symbol not in current.positions:
            continue
        current, payment = settle_funding(
            current,
            symbol,
            rates[symbol],
            mark_prices[symbol],
            funding_time,
            mark_price_is_estimated=symbol in estimated_marks,
        )
        if payment is not None:
            payments.append(payment)
    return current, tuple(payments)


# ----------------------------------------------------------------------
# 结算时刻
# ----------------------------------------------------------------------


class UnalignedFundingIntervalError(ValueError):
    """结算周期无法整除 24 小时。

    实测全市场只存在 1h / 4h / 8h 三种,都能整除 24,因此"结算时刻 =
    UTC 零点 + k × 周期"成立。若将来遇到不能整除的周期(例如 5h),这个
    假设会在跨日处崩掉——那时必须改为读取交易所公布的结算时刻表,而不是
    继续推算。明确报错是为了让那一天能被立刻发现,而不是悄悄错位。
    """


def funding_schedule(
    interval_hours: int, start: datetime, end: datetime, *, offset_seconds: int = 0
) -> Iterator[datetime]:
    """生成 `[start, end]` 内的标准结算时刻。

    用于**前向的模拟盘**(下一次结算在什么时候)与**数据完整性检查**
    (该有的结算是不是都回填到了)。历史回测则应当直接用录到的真实费率
    时间戳驱动,不要用本函数合成——真实数据里存在停机、上市首日不足一个
    周期等情况,合成时间表会凭空造出不存在的结算。

    **`offset_seconds` 默认 0,这个默认值是实测来的,不是猜的。** 合约元数据
    里有 `funding_offset` 字段,全部 889 个线性永续当前都是 0,且交易所自己
    公布的下次结算时刻对周期取模也为 0(即同样对齐到 UTC 零点)。

    但**字段存在本身就说明交易所支持非零偏移**,所以这里保留参数而不是把 0
    写死:哪天真出现偏移合约,要改的是数据管线(把 offset 带进 spec),
    而不是这段对齐逻辑。`tests/test_kernel_funding.py` 用录制的 889 合约
    fixture 守着"当前全为 0"这个前提,变了会立刻失败。
    """
    if interval_hours <= 0:
        raise ValueError(f"结算周期必须为正,收到 {interval_hours}")
    if 24 % interval_hours != 0:
        raise UnalignedFundingIntervalError(
            f"结算周期 {interval_hours}h 无法整除 24h,零点对齐假设不成立"
        )

    step = timedelta(hours=interval_hours)
    day = start.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    current = day + timedelta(seconds=offset_seconds)
    while current < start:
        current += step
    while current <= end:
        yield current
        current += step


def normalize_funding_time(ts: datetime, interval_hours: int) -> datetime:
    """把带抖动的结算时间戳吸附回标准槽位。

    **实测结算时间戳是 `00:00:01` / `00:00:02`,不是整点。**
    直接用相等比较去匹配"这一刻该不该结算"会全部落空,而按秒截断又会把
    `07:59:59` 这种负向抖动归到上一个槽位。因此这里取**最近**的槽位。

    返回的是标准时刻;抖动量由 `funding_time_drift` 单独给出,让"抖动多大"
    成为可观测的数据质量指标,而不是被静默吸收掉。
    """
    if 24 % interval_hours != 0:
        raise UnalignedFundingIntervalError(
            f"结算周期 {interval_hours}h 无法整除 24h,零点对齐假设不成立"
        )
    aware = ts.astimezone(UTC)
    day = aware.replace(hour=0, minute=0, second=0, microsecond=0)
    step = timedelta(hours=interval_hours)
    # 用 timedelta 相除而不是换算成秒:内核里不该出现 3600 这种量纲常数,
    # 硬编码扫描器会拦(而它拦得对——一个"秒数"混进来,下一个就是周期本身)。
    return day + round((aware - day) / step) * step


def funding_time_drift(ts: datetime, interval_hours: int) -> timedelta:
    """结算时间戳相对标准槽位的偏移。实测在 ±3 秒内(450 次结算样本)。

    偏移突然变大意味着交易所改了结算规则或数据源出了问题,属于该被看见的
    信号——所以它是一个返回值,而不是一个被吞掉的容差。
    """
    return ts.astimezone(UTC) - normalize_funding_time(ts, interval_hours)


def missing_funding_slots(
    observed: list[datetime], interval_hours: int, start: datetime, end: datetime
) -> list[datetime]:
    """`[start, end]` 内应有而实际缺失的结算时刻。

    资金费缺一次,回测里对应的成本就凭空消失一次——而曲线照样画得出来,
    不会有任何报错。所以完整性必须被主动检查,不能等着它自己暴露。
    """
    seen = {normalize_funding_time(ts, interval_hours) for ts in observed}
    return [slot for slot in funding_schedule(interval_hours, start, end) if slot not in seen]


def annualized_funding_cost(
    position: Position, spec: InstrumentSpec, rate: Decimal, mark_price: Decimal
) -> Decimal:
    """把单次费率折成年化成本比率,供因子分析与策略筛选使用。

    年化倍数 = 24 / 结算周期 × 365。**用合约自己的周期,不是 3**——4h 合约
    一天结算 6 次,按 8h 的 3 次算会把成本低估一半,而这类合约占 38%。
    返回值是相对名义价值的比率,正数表示持有该方向要付钱。
    """
    if position.is_flat or mark_price <= 0:
        return Decimal(0)
    periods_per_year = Decimal(24 * 365) / Decimal(spec.funding_interval_hours)
    paid = -funding_amount(position, rate, mark_price)
    return paid / notional(position, mark_price) * periods_per_year
