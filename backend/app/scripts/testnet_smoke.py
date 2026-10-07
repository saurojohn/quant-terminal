"""实盘下单链路的测试网冒烟验证(只对测试网,硬编码,不可切换)。

    uv run python -m app.scripts.testnet_smoke gateio
    uv run python -m app.scripts.testnet_smoke binance

凭据从 `backend/.env.testnet` 读(已在 .gitignore),格式:

    GATEIO_TESTNET_API_KEY=...
    GATEIO_TESTNET_API_SECRET=...
    BINANCE_TESTNET_API_KEY=...
    BINANCE_TESTNET_API_SECRET=...

**为什么要有这个脚本:** 实盘链路的单元测试用的都是假适配器,而这次审查发现的
两个致命问题——Gate.io 拒绝 32 位的 client order id、Gate.io 给 id 补 `t-` 前缀
导致幂等确认查不到自己的订单——假适配器根本测不出来。这里对真实测试网逐步核对
下单链路依赖的**每一条交易所行为假设**。

**安全:** 适配器以 `testnet=True` 构造,随后检查 ccxt 的 URL 确实指向测试网,
否则立即中止。只在 BTC/USDT:USDT 上交易,单笔名义价值约 150 USDT,结束时撤掉
全部挂单并平掉该合约的残余持仓。
"""

import asyncio
import os
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.domain.enums import OrderSide, OrderStatus, OrderType, PositionSide, TimeInForce
from app.exchanges.base import LiveExchangeAdapter
from app.exchanges.binance import BinanceAdapter
from app.exchanges.gateio import GateioAdapter
from app.services.live_engine import new_client_order_id

SYMBOL = "BTC/USDT:USDT"
TARGET_NOTIONAL = Decimal(150)
"""每笔单的目标名义价值。Binance 的 BTC 最小名义价值是 100 USDT,Gate.io 一张约 10 USDT。"""

ADAPTERS: dict[str, Any] = {"gateio": GateioAdapter, "binance": BinanceAdapter}


@dataclass
class Report:
    results: list[tuple[str, bool, str]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, ok, detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        return ok

    def warn(self, name: str, detail: str) -> None:
        """已知的交易所特性,不是链路 bug——单独列出来,不计入失败。"""
        self.results.append((name, True, detail))
        print(f"  [WARN] {name} — {detail}")

    def info(self, text: str) -> None:
        print(f"  [INFO] {text}")


def _load_env_file() -> None:
    path = Path(__file__).resolve().parents[2] / ".env.testnet"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _assert_sandbox(adapter: Any) -> None:
    """ccxt 的 URL 必须指向测试网,否则中止——这是唯一不能出错的一步。"""
    urls = str(adapter._exchange.urls.get("api"))
    if "testnet" not in urls:
        raise SystemExit(f"中止:适配器的 API 地址不像测试网,拒绝继续。urls={urls[:200]}")


async def _mark_price(adapter: Any) -> Decimal:
    ticker = await adapter._exchange.fetch_ticker(SYMBOL)
    return Decimal(str(ticker["last"]))


async def _position_qty(adapter: LiveExchangeAdapter) -> Decimal:
    """带符号的持仓数量(多为正、空为负);没有持仓为 0。"""
    for p in await adapter.fetch_positions():
        if p.symbol == SYMBOL:
            return p.qty if p.side is PositionSide.LONG else -p.qty
    return Decimal(0)


async def _flatten(adapter: LiveExchangeAdapter) -> None:
    qty = await _position_qty(adapter)
    if qty != 0:
        await adapter.place_order(
            SYMBOL, OrderSide.SELL if qty > 0 else OrderSide.BUY, OrderType.MARKET, abs(qty),
            reduce_only=True, client_order_id=new_client_order_id(), time_in_force=TimeInForce.IOC,
        )


async def run(exchange: str) -> int:
    _load_env_file()
    prefix = exchange.upper()
    key, secret = os.environ.get(f"{prefix}_TESTNET_API_KEY"), os.environ.get(f"{prefix}_TESTNET_API_SECRET")
    if not key or not secret:
        print(f"缺少 {prefix}_TESTNET_API_KEY / {prefix}_TESTNET_API_SECRET(放在 backend/.env.testnet)")
        return 2

    adapter: Any = ADAPTERS[exchange].authenticated(api_key=key, api_secret=secret, testnet=True)
    _assert_sandbox(adapter)
    report = Report()
    print(f"== {exchange} 测试网冒烟验证 ==")
    try:
        await _scenario(adapter, report)
    finally:
        print("-- 清理:撤掉全部挂单、平掉残余持仓")
        try:
            for symbol, ack in await adapter.fetch_open_orders():
                if symbol == SYMBOL:
                    await adapter.cancel_order(symbol, ack.exchange_order_id)
            await _flatten(adapter)
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] 清理失败,请到测试网后台手工处理:{exc!r}")
        await adapter.close()

    failed = [r for r in report.results if not r[1]]
    print(f"\n{len(report.results) - len(failed)}/{len(report.results)} 项通过")
    return 1 if failed else 0


async def _scenario(adapter: Any, r: Report) -> None:
    # 1. 合约规格与账户
    instruments = await adapter.fetch_instruments()
    r.check("加载合约规格", any(i.symbol == SYMBOL for i in instruments), f"{len(instruments)} 个合约")
    inst = adapter.instrument(SYMBOL)
    r.info(f"{SYMBOL}: contract_size={inst.contract_size} qty_step={inst.qty_step} "
           f"tick={inst.tick_size} min_notional={inst.min_notional}")
    balance = await adapter.fetch_balance()
    if not r.check("查询余额", balance.total > 0, f"total={balance.total} free={balance.free} {balance.currency}"):
        print("  测试网账户没有资金,后续步骤无法进行。请先在测试网领取测试币。")
        return
    try:
        await adapter.set_position_mode(False)
        r.check("设置单向持仓模式", True)
    except Exception as exc:  # noqa: BLE001
        # Gate.io 在已经是目标模式时返回 NO_CHANGE(ccxt 抛 InvalidOrder)——等于已就位。
        # 注意:app 里目前没有任何调用点会设置交易所的持仓/保证金模式,账户上的
        # position_mode 只是个标签,所以这一步的行为只是信息,不是链路的一部分。
        already = "NO_CHANGE" in str(exc)
        r.check("设置单向持仓模式(已是单向则视为通过)", already, repr(exc)[:160])
    try:
        await adapter.set_leverage(SYMBOL, 2)
        r.check("设置杠杆 2x", True)
    except Exception as exc:  # noqa: BLE001
        r.check("设置杠杆 2x", False, repr(exc))

    price = await _mark_price(adapter)
    qty = adapter.round_qty(SYMBOL, TARGET_NOTIONAL / price)
    far_price = adapter.round_price(SYMBOL, price * Decimal("0.97"))
    r.info(f"最新价 {price},下单量 {qty},挂单价 {far_price}")

    # 2. 自动生成的 client id 必须被交易所接受(Gate.io 上限 28 字符)
    cid = new_client_order_id()
    try:
        ack = await adapter.place_order(
            SYMBOL, OrderSide.BUY, OrderType.LIMIT, qty, price=far_price,
            client_order_id=cid, time_in_force=TimeInForce.GTC,
        )
    except Exception as exc:  # noqa: BLE001
        r.check("限价单被接受(自动生成的 client id)", False, repr(exc))
        return
    r.check("限价单被接受(自动生成的 client id)", ack.status in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED),
            f"status={ack.status.value} exchange_order_id={ack.exchange_order_id} client_id_len={len(cid)}")
    r.check("回报里的 client_order_id 与提交时一致", ack.client_order_id == cid,
            f"提交 {cid!r},回报 {ack.client_order_id!r}")

    # 3. 幂等确认路径:用 client id 查得到自己刚提交的订单
    found = await adapter.fetch_order_by_client_id(SYMBOL, cid)
    r.check("fetch_order_by_client_id 能查到刚提交的订单",
            found is not None and found.exchange_order_id == ack.exchange_order_id)
    open_orders = await adapter.fetch_open_orders()
    r.check("fetch_open_orders 里的 client_order_id 与本地一致",
            any(a.client_order_id == cid for s, a in open_orders if s == SYMBOL))

    # 4. 撤单
    await adapter.cancel_order(SYMBOL, ack.exchange_order_id)
    after = await adapter.fetch_order_by_client_id(SYMBOL, cid)
    r.check("撤单后订单状态为 CANCELED", after is not None and after.status is OrderStatus.CANCELED,
            f"status={after.status.value if after else None}")

    # 5. 重试的前提:同一个 client id 再提交一次,交易所是否拒绝?(用全新的 id,
    #    不与上面的撤单检查互相干扰。**这一项失败不代表链路坏了**,而是说明
    #    交易所不替我们保证幂等——重试路径的安全完全靠"重试前先查一遍"。)
    dcid = new_client_order_id()
    first = await adapter.place_order(
        SYMBOL, OrderSide.BUY, OrderType.LIMIT, qty, price=far_price,
        client_order_id=dcid, time_in_force=TimeInForce.GTC,
    )
    try:
        await adapter.place_order(
            SYMBOL, OrderSide.BUY, OrderType.LIMIT, qty, price=far_price,
            client_order_id=dcid, time_in_force=TimeInForce.GTC,
        )
        rejected = False
    except Exception as exc:  # noqa: BLE001
        rejected = True
        r.info(f"重复 client id 的响应:{type(exc).__name__}: {str(exc)[:140]}")
    dup_open = [a for s, a in await adapter.fetch_open_orders() if s == SYMBOL and a.client_order_id == dcid]
    if len(dup_open) == 1:
        r.check("交易所拒绝同一 client id 的重复提交(幂等由交易所保证)", True,
                f"重复提交{'被拒' if rejected else '未报错'}")
    else:
        r.warn("交易所不拒绝同一 client id 的重复提交",
               f"同 id 挂单数 {len(dup_open)}。重试路径的安全完全靠'重试前先精确查一遍'")
    for a in dup_open:
        await adapter.cancel_order(SYMBOL, a.exchange_order_id)
    if not dup_open:
        await adapter.cancel_order(SYMBOL, first.exchange_order_id)

    # 6. 市价开多 → 成交、持仓、成交明细
    before_trades = len(await adapter.fetch_my_trades(SYMBOL))
    mcid = new_client_order_id()
    mack = await adapter.place_order(
        SYMBOL, OrderSide.BUY, OrderType.MARKET, qty, client_order_id=mcid, time_in_force=TimeInForce.IOC,
    )
    await asyncio.sleep(2)
    got = await adapter.fetch_order_by_client_id(SYMBOL, mcid)
    r.check("市价买单成交", got is not None and got.status is OrderStatus.FILLED,
            f"status={got.status.value if got else None} filled={got.filled_qty if got else None}")
    r.check("成交数量 = 下单数量(张数换算正确)", got is not None and got.filled_qty == qty,
            f"下单 {qty},成交 {got.filled_qty if got else None}")
    pos = await _position_qty(adapter)
    r.check("持仓数量为正且等于成交量", pos == qty, f"持仓 {pos}")
    trades = await adapter.fetch_my_trades(SYMBOL)
    mine = [t for t in trades if t.exchange_order_id == mack.exchange_order_id]
    r.check("fetch_my_trades 能按 exchange_order_id 对上成交", len(mine) >= 1 and len(trades) > before_trades,
            f"{len(mine)} 笔,总成交 {len(trades)}")
    if mine:
        r.check("成交数量合计 = 下单数量", sum((t.qty for t in mine), Decimal(0)) == qty,
                f"{sum((t.qty for t in mine), Decimal(0))}")
        r.info(f"成交示例:price={mine[0].price} fee={mine[0].fee} maker={mine[0].is_maker} ts={mine[0].ts}")

    # 7. reduce-only 平仓
    await adapter.place_order(
        SYMBOL, OrderSide.SELL, OrderType.MARKET, qty, reduce_only=True,
        client_order_id=new_client_order_id(), time_in_force=TimeInForce.IOC,
    )
    await asyncio.sleep(2)
    r.check("reduce-only 卖单平掉多头", await _position_qty(adapter) == 0)

    # 8. 空头:持仓数量的符号约定(紧急平仓依赖它)
    await adapter.place_order(
        SYMBOL, OrderSide.SELL, OrderType.MARKET, qty, client_order_id=new_client_order_id(),
        time_in_force=TimeInForce.IOC,
    )
    await asyncio.sleep(2)
    raw = [p for p in await adapter.fetch_positions() if p.symbol == SYMBOL]
    r.check("空头持仓:side=SHORT 且 qty 为无符号正数",
            len(raw) == 1 and raw[0].side is PositionSide.SHORT and raw[0].qty == qty,
            f"{[(p.side.value, p.qty) for p in raw]}")
    r.check("空头持仓带符号后为负", await _position_qty(adapter) == -qty)
    await adapter.place_order(
        SYMBOL, OrderSide.BUY, OrderType.MARKET, qty, reduce_only=True,
        client_order_id=new_client_order_id(), time_in_force=TimeInForce.IOC,
    )
    await asyncio.sleep(2)
    r.check("reduce-only 买单平掉空头", await _position_qty(adapter) == 0)


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in ADAPTERS:
        raise SystemExit(f"用法: python -m app.scripts.testnet_smoke {{{'|'.join(ADAPTERS)}}}")
    raise SystemExit(asyncio.run(run(sys.argv[1])))


if __name__ == "__main__":
    main()
