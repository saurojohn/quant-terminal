"""紧急平仓与全局停止。

**熔断不平仓。** `trip_kill_switch` 只设两个布尔标志——它阻止**下一次**调仓,
但此刻的持仓原封不动地留在交易所。名字比它实际做的事大得多,而这个落差在
凌晨最要命:运维收到告警打开终端,发现唯一能做的是逐个账户取消勾选"启用
自动调仓",再逐笔手动下 reduce_only 平仓单。

这个模块只做**不可逆的那一半**:撤掉全部挂单、对每个持仓下一张 reduce_only
市价单。

可逆的那一半(把自动调仓关掉)刻意**不在这里**——它只是把
`AutoTradeConfig.enabled` 置 false,由 `app/api/emergency.py` 直接用既有的
仓储方法完成。两者分开是因为可逆性完全不同:停自动调仓随时能再打开,平仓
会真实地实现浮亏、付出手续费和滑点。绑在一个动作上,等于让"我先停下来想想"
这个最常见的意图必须付出平仓的代价。
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from app.domain.enums import OrderSide, OrderType, TimeInForce
from app.services.live_engine import LiveTradingEngine
from app.services.paper_engine import PaperTradingEngine

logger = logging.getLogger(__name__)

Engine = PaperTradingEngine | LiveTradingEngine


@dataclass
class EmergencyCloseResult:
    """一次紧急平仓的结果。**逐项记录成败,不是一个整体的 ok/fail。**

    平仓是一笔一笔发出去的,中间任何一笔都可能被交易所拒(最小下单量、
    风控限制、瞬时限频)。返回"整体失败"会让调用方无从判断哪些已经平掉了
    ——而在紧急场景下,"我现在还剩什么敞口"正是唯一要紧的问题。
    """

    cancelled_orders: list[int] = field(default_factory=list)
    closed: list[dict[str, object]] = field(default_factory=list)
    failed: list[dict[str, object]] = field(default_factory=list)

    @property
    def fully_flat(self) -> bool:
        """全部持仓都成功下出了平仓单。

        **注意这不等于"仓位已经归零"**:市价单发出去了不代表已经成交,
        实盘尤其如此。调用方应当据此提示用户去核对,而不是直接宣布已平。
        """
        return not self.failed


async def cancel_all_open_orders(engine: Engine) -> list[int]:
    """撤掉全部挂单。**必须在平仓之前做。**

    留着挂单去平仓会打架:一张没撤的限价买单可能在平仓单成交之后立刻又把
    仓位开回来,于是"紧急平仓"的结果是仓位换了个方向继续存在。
    """
    cancelled: list[int] = []
    for pending in await engine.pending_orders():
        try:
            if await engine.cancel_order_by_id(pending.id):
                cancelled.append(pending.id)
        except Exception:
            # 撤单失败不该阻断平仓——挂单还在最多是多一个敞口,而不平仓
            # 是全部敞口都留着。两害相权,继续往下走。
            logger.exception(
                "紧急停止:撤单 %d 失败,继续尝试平仓", pending.id,
                extra={"order_id": pending.id, "event": "emergency_cancel_failed"},
            )
    return cancelled


async def close_all_positions(engine: Engine, *, ts: datetime) -> EmergencyCloseResult:
    """撤单 + 对每个持仓下一张 reduce_only 市价单。

    **市价单而不是限价单**:紧急平仓要的是确定性成交,不是好价格。限价单
    在急跌行情里挂着不成交,等于什么都没做。

    **`reduce_only=True` 是这里最要紧的一个参数**:没有它,一张方向算错的
    平仓单会直接开出反向仓位——本意是把敞口清零,结果是把敞口翻倍。
    """
    result = EmergencyCloseResult()
    result.cancelled_orders = await cancel_all_open_orders(engine)

    for position in await engine.positions():
        if position.qty == 0:
            continue
        # **方向由 `qty` 的符号表达**(正=多、负=空,见
        # `app/engine/position.py` 的模块文档),`PositionView` 上没有独立的
        # side 字段。多头用卖单平,空头用买单平。
        side = OrderSide.SELL if position.qty > 0 else OrderSide.BUY
        qty = abs(position.qty)
        try:
            placed = await engine.place_order(
                exchange=engine.account_row.exchange or "",
                symbol=position.symbol,
                side=side,
                order_type=OrderType.MARKET,
                qty=qty,
                reduce_only=True,
                time_in_force=TimeInForce.IOC,
                ts=ts,
            )
            # **`place_order` 被交易所拒单、或提交结果未知时不抛异常,而是返回
            # `accepted=False`。** 只靠 try/except 判成败,会把这些都记成"已
            # 平",而仓位其实还在——这个函数只在出事时才会被调用。
            if not placed.accepted:
                reason = placed.rejection.message if placed.rejection is not None else "未知原因"
                result.failed.append({"symbol": position.symbol, "error": reason})
                logger.error(
                    "紧急平仓:%s 平仓单未被接受:%s",
                    position.symbol, reason,
                    extra={"symbol": position.symbol, "event": "emergency_close_rejected"},
                )
                continue
            result.closed.append({"symbol": position.symbol, "qty": str(qty), "side": side.value})
            logger.warning(
                "紧急平仓:%s 下出 %s %s",
                position.symbol, side.value, qty,
                extra={"symbol": position.symbol, "event": "emergency_close"},
            )
        except Exception as exc:
            # **一笔失败不放弃其余的。** 紧急场景下平掉 4/5 远好过因为第一笔
            # 被拒就一笔都不平。
            result.failed.append({"symbol": position.symbol, "error": str(exc)})
            logger.exception(
                "紧急平仓:%s 失败",
                position.symbol,
                extra={"symbol": position.symbol, "event": "emergency_close_failed"},
            )
    return result
