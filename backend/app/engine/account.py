"""账户状态与保证金计算。

**全仓与逐仓的本质区别**在于"这个仓位能动用多少钱":

* **全仓(cross)**:所有仓位共享整个账户权益。一个仓位浮盈能撑住另一个
  仓位的浮亏,但反过来,一个仓位爆掉会拖累全部——强平是账户级的。
* **逐仓(isolated)**:每个仓位分到一笔独立保证金,盈亏与强平都只在这笔钱
  的范围内发生。爆掉一个仓位不影响其他仓位。

这个区别贯穿本模块:全仓的权益/可用保证金是账户级聚合,逐仓则要按仓位
单独算。把两者混在一个公式里是强平逻辑出错的常见根源,所以这里明确分开。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal

from app.domain.enums import MarginMode, PositionMode
from app.domain.margin import maintenance_margin as tiered_maintenance_margin
from app.engine.position import FillEffect, Position, apply_fill, notional, unrealized_pnl
from app.engine.spec import InstrumentSpec


class MissingMarginTiersError(ValueError):
    """合约的维持保证金档位缺失。

    **明确报错而非假设为 0**:档位缺失时返回 0 会让强平判定永远不触发,
    回测中的仓位可以无限亏损而不被平掉——这是比崩溃危险得多的失败模式。
    """


@dataclass(frozen=True)
class Account:
    """一个交易账户的完整状态。回测与模拟盘共用(AD-1)。"""

    wallet_balance: Decimal
    """钱包余额:已结算的资金。含已实现盈亏、手续费、资金费,不含浮盈浮亏。"""

    margin_mode: MarginMode = MarginMode.CROSS
    position_mode: PositionMode = PositionMode.ONE_WAY
    positions: Mapping[str, Position] = field(default_factory=dict)

    def position(self, symbol: str) -> Position | None:
        return self.positions.get(symbol)

    def with_position(self, position: Position) -> "Account":
        """返回替换了某个仓位的新账户。无持仓时把它从字典里移除。"""
        positions = dict(self.positions)
        if position.is_flat and position.isolated_margin == 0:
            positions.pop(position.symbol, None)
        else:
            positions[position.symbol] = position
        return replace(self, positions=positions)


# ----------------------------------------------------------------------
# 单仓位视角
# ----------------------------------------------------------------------


def position_maintenance_margin(
    position: Position, spec: InstrumentSpec, mark_price: Decimal
) -> Decimal:
    """强平触发所要求的保证金 = 分档维持保证金 + 预留的平仓手续费。

    档位作为数据随 spec 传入,内核只调用 `app/domain/margin.py` 的纯函数——
    不感知交易所差异(AD-2)。

    **平仓手续费预留是这条不变量唯一的注入点。** 全仓、逐仓、强平价求解、
    级联排序、二分验证——所有路径都经过这个函数,所以费率只在这里加一次,
    各条路径就不可能对不上。`spec.liquidation_fee_rate` 默认 0,即"不预留",
    与加入这一项之前的行为完全一致。
    """
    if not spec.margin_tiers:
        raise MissingMarginTiersError(
            f"{spec.symbol} 缺少维持保证金档位;返回 0 会让强平判定永不触发,故拒绝计算"
        )
    position_notional = notional(position, mark_price)
    tiered = tiered_maintenance_margin(spec.margin_tiers, position_notional)
    return tiered + spec.liquidation_fee_rate * position_notional


def position_initial_margin(
    position: Position, spec: InstrumentSpec, mark_price: Decimal
) -> Decimal:
    """起始保证金 = 名义价值 / 杠杆。"""
    if position.leverage <= 0:
        raise ValueError(f"{spec.symbol} 杠杆必须为正,当前 {position.leverage}")
    return notional(position, mark_price) / position.leverage


def _isolated_margin_target(position: Position, spec: InstrumentSpec, price: Decimal) -> Decimal:
    """逐仓仓位在给定价格/杠杆下**应该**占用多少保证金。空仓恒为 0。"""
    if position.is_flat:
        return Decimal(0)
    return position_initial_margin(position, spec, price)


def apply_fill_to_account(
    account: Account,
    position: Position,
    spec: InstrumentSpec,
    fill_qty: Decimal,
    fill_price: Decimal,
    fee: Decimal,
) -> tuple[Account, FillEffect]:
    """把一笔成交完整应用到账户上(AD-9)。

    这是回测引擎(`app/backtest/engine.py`)与模拟盘引擎
    (`app/services/paper_engine.py`)**共用**的落点——两边过去各自重复
    "调 `apply_fill` 拿到新仓位,再手动拼 `wallet_balance`" 这几行,行为
    看似一样,却都漏了同一件事:逐仓模式下 `Position.isolated_margin`
    从未被写入过任何非零值,`used_margin`/`margin_ratio`/强平校验因此对
    逐仓账户形同虚设。挂到这里成为唯一入口,就不会再出现"两边各写一遍,
    改一边忘了另一边"的分叉。

    **全仓下这个函数的行为与改动前完全一致**——`isolated_margin` 恒为 0,
    只有 `margin_mode is ISOLATED` 才会进到保证金转移那一支,不会动到已经
    验证过的全仓路径。

    **逐仓下的转移规则只有一条公式,不按"开仓/加仓/减仓/平仓/反手"分支**:
    把这笔成交后的仓位目标保证金算出来(`_isolated_margin_target`,平仓后
    自然是 0),与成交前的 `isolated_margin` 一减,差额从 `wallet_balance`
    转入/转出——加仓时目标变大,差额为正,从钱包补足;减仓/平仓时目标变小
    甚至归零,差额为负,释放回钱包;反手是"先平后开"的复合结果,套进同一
    条公式里自然成立,不需要单独分支。这与 `margin_surplus`
    (`app/engine/liquidation.py`)用一个不变量覆盖全仓/逐仓是同一个理由:
    分支越少,两条路径各自改出不一致的机会就越少。
    """
    effect = apply_fill(position, fill_qty, fill_price)

    if account.margin_mode is not MarginMode.ISOLATED:
        new_wallet = account.wallet_balance + effect.realized_pnl - fee
        return replace(account, wallet_balance=new_wallet).with_position(effect.position), effect

    target = _isolated_margin_target(effect.position, spec, fill_price)
    margin_delta = target - position.isolated_margin
    new_wallet = account.wallet_balance + effect.realized_pnl - fee - margin_delta
    new_position = replace(effect.position, isolated_margin=target)
    return replace(account, wallet_balance=new_wallet).with_position(new_position), effect


# ----------------------------------------------------------------------
# 账户视角
# ----------------------------------------------------------------------


def total_unrealized_pnl(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> Decimal:
    return sum(
        (
            unrealized_pnl(p, mark_prices[symbol])
            for symbol, p in account.positions.items()
            if symbol in specs and symbol in mark_prices
        ),
        Decimal(0),
    )


def equity(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> Decimal:
    """账户权益 = 钱包余额 + 全部未实现盈亏。"""
    return account.wallet_balance + total_unrealized_pnl(account, specs, mark_prices)


def used_margin(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> Decimal:
    """已用保证金。

    全仓下是各仓位起始保证金之和;逐仓下是各仓位分配的独立保证金之和——
    逐仓的独立保证金是"划拨出去的钱",与按当前标记价重算的起始保证金不是
    一回事,这里不能混用。
    """
    if account.margin_mode is MarginMode.ISOLATED:
        return sum((p.isolated_margin for p in account.positions.values()), Decimal(0))
    return sum(
        (
            position_initial_margin(p, specs[symbol], mark_prices[symbol])
            for symbol, p in account.positions.items()
            if symbol in specs and symbol in mark_prices
        ),
        Decimal(0),
    )


def available_margin(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> Decimal:
    """可用保证金 = 权益 − 已用保证金。可以为负(意味着已处于危险区)。"""
    return equity(account, specs, mark_prices) - used_margin(account, specs, mark_prices)


def total_maintenance_margin(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> Decimal:
    return sum(
        (
            position_maintenance_margin(p, specs[symbol], mark_prices[symbol])
            for symbol, p in account.positions.items()
            if symbol in specs and symbol in mark_prices
        ),
        Decimal(0),
    )


def missing_mark_data_symbols(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> frozenset[str]:
    """哪些持仓因为缺 spec 或标记价,被 `equity`/`used_margin`/`total_
    maintenance_margin` 静默排除在计算之外。

    **这几个函数本身不在这里报错或警告——它们是纯函数(AD-1),不做 IO,
    静默跳过缺数据的仓位是刻意的行为**(与 `MissingMarginTiersError` 不
    是同一类问题:档位缺失是配置错误,可以直接拒绝;标记价缺失在回测里
    是**预期会发生**的真实场景,DESIGN.md §7 明确写着"该 bar 标记为缺失,
    策略可见但不可交易",硬中断整个回测反而是更糟的失败模式)。

    但"跳过"和"这件事没有发生过"是两回事——一个仓位被排除在权益/保证金
    计算之外,会让账户看起来比实际更安全(缺失仓位如果正在亏损,权益被
    高估;如果正在盈利,风险容忍度被低估),这在数据质量最差的时候恰好
    最危险(代码审查发现)。这个函数把"发生了跳过"这件事变成一个显式、
    可查询的信号,交给愿意做 IO 的调用方(比如 `app/services/paper_engine.py`
    的日志)决定要不要告警——内核本身保持纯函数,不替调用方做这个决定。
    """
    return frozenset(
        symbol
        for symbol, position in account.positions.items()
        if not position.is_flat and (symbol not in specs or symbol not in mark_prices)
    )


def margin_ratio(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> Decimal | None:
    """保证金率 = 维持保证金 / 权益。越接近 1 越危险,≥1 即触发强平。

    无持仓或权益非正时返回 None——此时"比率"没有意义,强行返回一个数字
    会让下游读到误导性的安全感。
    """
    maintenance = total_maintenance_margin(account, specs, mark_prices)
    if maintenance == 0:
        return None
    account_equity = equity(account, specs, mark_prices)
    if account_equity <= 0:
        return None
    return maintenance / account_equity


# ----------------------------------------------------------------------
# 杠杆调整(AD-5)
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class LeverageChange:
    """一次杠杆变更的审计记录。

    回测报告里必须能画出杠杆使用时序——否则分不清"策略赚钱是靠 alpha
    还是靠临时加杠杆"(DESIGN.md §7)。
    """

    symbol: str
    from_leverage: int
    to_leverage: int


@dataclass(frozen=True)
class LeverageChangeResult:
    account: Account
    change: LeverageChange | None
    rejection: str | None = None
    """被拒绝的原因。成功时为 None。"""

    @property
    def accepted(self) -> bool:
        return self.rejection is None


def set_leverage(
    account: Account,
    spec: InstrumentSpec,
    symbol: str,
    leverage: int,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> LeverageChangeResult:
    """调整某个仓位的杠杆(AD-5:杠杆是可变状态,不是开仓时固定的常量)。

    **两项安全校验,任一不通过即拒绝**:

    1. 调整后可用保证金不为负——降低杠杆会提高起始保证金占用,钱不够就不该允许。
    2. 调整后不会立即触发强平——提高杠杆会推近强平价,推过头等于自己按下爆仓键。

    拒绝时返回原因而非抛异常:策略调杠杆失败是**正常的业务结果**(交易所也是
    这么表现的),不该中断整个回测。`ctx.set_leverage()` 因此返回布尔值。
    """
    position = account.position(symbol)
    if position is None:
        return LeverageChangeResult(account, None, f"{symbol} 无持仓,无法调整杠杆")

    if leverage <= 0:
        return LeverageChangeResult(account, None, f"杠杆必须为正,收到 {leverage}")
    if leverage > spec.max_leverage:
        return LeverageChangeResult(
            account, None, f"杠杆 {leverage} 超过 {symbol} 上限 {spec.max_leverage}"
        )
    if leverage == position.leverage:
        return LeverageChangeResult(account, None, None)

    if account.margin_mode is MarginMode.ISOLATED:
        # 逐仓改杠杆等价于"按新杠杆重新分配这个仓位该占用多少保证金"——
        # 升杠杆释放保证金回钱包,降杠杆从钱包补足,与 `apply_fill_to_account`
        # 同一条目标公式(AD-9),差额同样在 wallet_balance 与
        # isolated_margin 之间转移,不是只改一个 leverage 字段就完事。
        mark = mark_prices.get(symbol)
        if mark is None:
            return LeverageChangeResult(account, None, f"{symbol} 暂无标记价,无法调整逐仓保证金")
        new_position = replace(position, leverage=leverage)
        target = _isolated_margin_target(new_position, spec, mark)
        margin_delta = target - position.isolated_margin
        new_position = replace(new_position, isolated_margin=target)
        candidate = replace(
            account, wallet_balance=account.wallet_balance - margin_delta
        ).with_position(new_position)
    else:
        candidate = account.with_position(replace(position, leverage=leverage))

    if available_margin(candidate, specs, mark_prices) < 0:
        return LeverageChangeResult(
            account,
            None,
            f"调整到 {leverage}x 后可用保证金为负,保证金不足",
        )

    if would_be_liquidated(candidate, specs, mark_prices):
        return LeverageChangeResult(
            account,
            None,
            f"调整到 {leverage}x 后将立即触发强平",
        )

    return LeverageChangeResult(
        candidate,
        LeverageChange(symbol=symbol, from_leverage=position.leverage, to_leverage=leverage),
    )


def would_be_liquidated(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> bool:
    """强平不变量检查(完整的强平引擎在 Task 13)。

    * 全仓:`权益 < Σ 维持保证金` → 账户级强平
    * 逐仓:任一仓位 `独立保证金 + 该仓位未实现盈亏 < 该仓位维持保证金` → 该仓位强平

    这里只做判定,不执行强平——`set_leverage` 需要它来做安全校验。
    """
    if account.margin_mode is MarginMode.ISOLATED:
        for symbol, position in account.positions.items():
            if symbol not in specs or symbol not in mark_prices or position.is_flat:
                continue
            spec, mark = specs[symbol], mark_prices[symbol]
            position_equity = position.isolated_margin + unrealized_pnl(position, mark)
            if position_equity < position_maintenance_margin(position, spec, mark):
                return True
        return False

    if not account.positions:
        return False
    return equity(account, specs, mark_prices) < total_maintenance_margin(
        account, specs, mark_prices
    )
