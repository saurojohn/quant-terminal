"""无未来函数防护(Task 17)★。

**本文件的核心是 `TestOracleCannotProfitThroughContext`。**

验收标准要求"构造一个只有能看到未来才能盈利的策略,断言它无法盈利"。
光断言"它没赚钱"是**不够的**——一个什么都不做的策略也没赚钱。所以这里用
**对照实验**:

* **先证明数据可被利用**:同一个策略,直接把未来数据喂给它(绕过 Context),
  它必须赚得盆满钵满。这一步是在证明本测试**有牙齿**——如果连作弊都赚不到钱,
  那"没赚到钱"就什么也说明不了。
* **再证明防线拦住了它**:同一个策略走 `ctx.history`,拿到的数据里**不含**
  未来那一根,收益因此退化为噪声减手续费。

两步都做,结论才成立。只做第二步的测试,是这类"防护"最常见的自欺形式。

**但这段话原先高估了收益对照实验、低估了下面的结构性断言。** 实测:把
`ctx.history` 改成多看一根(一根货真价实的未来函数),收益对照那三条**全部
照常通过**,抓住它的是 `TestStructuralTruncation` 和
`test_history_never_contains_the_next_bar` 这类"history[-1] 必须恰好是当根
收盘价"的结构性断言。原因是 AD-4:订单在下一根开盘成交,所以"提前知道一根"
的优势被稀释掉大半(基线 23 → 494),而当时的阈值放行到 1,542。

结论不是"对照实验没用",而是:**在这个引擎里,结构性断言是更锋利的那把刀**,
对照实验是粗一档的兜底。阈值已按实测收紧,两者都留着。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest

from app.backtest.context import Context, SymbolPanel
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def spec(taker: str = "0") -> InstrumentSpec:
    return InstrumentSpec(
        symbol=BTC,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0),
                max_leverage=100,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(0),
        taker_fee=Decimal(taker),
    )


def random_walk(n: int = 200, seed: int = 20260101) -> list[Kline]:
    """一条**不可从历史预测**的随机游走。

    这一点是本测试成立的前提:如果价格序列本身有可从过去推断的规律,
    那么"走 Context 的策略赚了钱"就既可能是防线失效、也可能是它真的
    学到了规律,结论无法区分。固定 seed 保证可复现。
    """
    rng = np.random.default_rng(seed)
    steps = rng.normal(loc=0.0, scale=200.0, size=n)
    prices = 60000.0 + np.cumsum(steps)

    bars: list[Kline] = []
    for i, price in enumerate(prices):
        value = Decimal(str(round(float(price), 2)))
        bars.append(
            Kline(
                open_time=T0 + i * HOUR,
                open=value, high=value, low=value, close=value,
                volume=Decimal(1), quote_volume=value, trades=1,
            )
        )
    return bars


class OracleStrategy:
    """**只有能看到未来才能盈利的策略。**

    **它必须往前看两根,不是一根。** 这一点是 T+1 成交模型的直接推论,
    第一版写成看一根时作弊版只赚了 494(几乎等于零),查出来才明白:

        在 bar i 收盘下单 → 在 bar i+1 的**开盘价**成交 → 持仓的盈亏
        取决于 i+1 之后的走势

    也就是说,预测"i → i+1 的涨跌"毫无用处——等你成交时那段行情已经走完了。
    要靠作弊赚钱,得预测"i+1 → i+2",即**成交之后**的那一段。

    这本身就是 AD-4 的一个强性质:**T+1 成交让"能看到下一根"变得一文不值**,
    真正危险的是能看到两根之后。防线因此不能只挡住一根。

    `cheat=True` 时直接从原始序列读 `closes[i+2] - closes[i+1]`(绕过 Context);
    `cheat=False` 时只能用 `ctx.history`,而它被游标截断在第 i 根。
    """

    def __init__(self, bars: list[Kline], *, cheat: bool) -> None:
        self._closes = [float(b.close) for b in bars]
        self._cheat = cheat
        self._index = -1
        self.history_lengths: list[int] = []
        self.last_seen: list[float] = []

    def on_start(self, ctx: Context) -> None:
        return None

    def on_bar(self, ctx: Context) -> None:
        self._index += 1

        history = ctx.history(BTC, "close", lookback=5)
        self.history_lengths.append(len(history))
        if len(history) > 0:
            self.last_seen.append(float(history[-1]))

        if self._cheat:
            # 作弊路径:直接从原始序列读**成交之后**那一段 —— 绕过 Context。
            # 用 i+2 与 i+1 而不是 i+1 与 i,理由见类文档字符串。
            fill_at, after = self._index + 1, self._index + 2
            if after >= len(self._closes):
                return
            signal = self._closes[after] - self._closes[fill_at]
        else:
            # 诚实路径:只能用 ctx.history。它够不到下一根,所以这个
            # "预测"实际上只是最近两根的差分 —— 对随机游走毫无预测力。
            if len(history) < 2:
                return
            signal = float(history[-1]) - float(history[-2])

        target = Decimal("0.5") if signal > 0 else Decimal("-0.5")
        current = ctx.portfolio.qty(BTC)
        delta = target - current
        if delta != 0:
            ctx.order(BTC, delta)

    def on_fill(self, ctx: Context, fill: object) -> None:
        return None

    def on_funding(self, ctx: Context, payment: object) -> None:
        return None

    def on_liquidation(self, ctx: Context, event: object) -> None:
        return None


def run(strategy: OracleStrategy, bars: list[Kline], taker: str = "0"):
    timeline = list(build_timeline({BTC: bars}, {BTC: Listing(BTC, T0)}, HOUR))
    engine = BacktestEngine(
        {BTC: spec(taker)},
        Account(wallet_balance=Decimal(1_000_000), margin_mode=MarginMode.CROSS),
        strategy,
        BacktestConfig(),
        panels={BTC: SymbolPanel.from_klines(bars)},
    )
    return engine.run(timeline)


def realised_pnl(result) -> Decimal:  # type: ignore[no-untyped-def]
    return sum((f.realized_pnl - f.fee for f in result.fills), Decimal(0))


# ----------------------------------------------------------------------


class TestOracleCannotProfitThroughContext:
    """对照实验:同一个策略,作弊 vs 走 Context。"""

    BARS = random_walk()

    def test_cheating_version_makes_a_large_profit(self) -> None:
        """**先证明这个测试有牙齿。**

        直接把未来数据喂给策略,它必须赚很多——否则"走 Context 没赚钱"
        就可能只是因为这段数据根本无利可图,证明不了防线起了作用。
        """
        result = run(OracleStrategy(self.BARS, cheat=True), self.BARS)
        profit = realised_pnl(result)

        assert profit > Decimal(10_000), (
            f"能看到未来却只赚了 {profit},说明这段数据不够有区分力,"
            "后面那条'走 Context 赚不到钱'的断言就失去意义了"
        )

    def test_honest_version_cannot_reproduce_that_profit(self) -> None:
        """**再证明防线拦住了它。** 同一个策略走 `ctx.history`,赚不到那笔钱。

        **阈值是量出来的,不是拍出来的。** 实测这三个数:

        * 作弊版 15,423
        * 诚实版(基线)**23.46** —— 随机游走上没有 alpha,这就是"没有优势"
          长什么样
        * 诚实版(把 `ctx.history` 改成多看一根,即真实的一根未来函数)
          **494.27**

        第一版的判据是 `honest < cheat / 10`,也就是放行到 1,542 —— 那是基线的
        **65 倍**,注入真实未来函数之后的 494 稳稳落在里面,**这条测试当时抓
        不到它**(抓到它的是下面两条结构性断言)。收紧到 `cheat / 100`(154):
        比基线高 6.5 倍,留足噪声余量,同时把 494 挡在外面。
        """
        cheat = realised_pnl(run(OracleStrategy(self.BARS, cheat=True), self.BARS))
        honest = realised_pnl(run(OracleStrategy(self.BARS, cheat=False), self.BARS))

        assert honest < cheat / 100, (
            f"走 Context 的收益 {honest} 相对作弊的 {cheat} 偏高 —— 防线可能漏了。"
            f"基线约 23,注入一根未来函数会到约 494"
        )

    def test_honest_version_does_not_profit_after_costs(self) -> None:
        """加上真实 taker 费率后,诚实版本必须是亏的。

        对随机游走做差分预测本就没有 alpha,再扣手续费只能亏——**赚钱才是
        出了问题的信号**。
        """
        result = run(OracleStrategy(self.BARS, cheat=False), self.BARS, taker="0.00075")
        assert realised_pnl(result) < 0

    def test_history_never_contains_the_next_bar(self) -> None:
        """**最直接的结构性断言**:每一根上,`history[-1]` 都恰好是当根收盘价,
        而不是下一根的。

        前面几条是从收益侧间接推断,这一条直接检查数据本身。
        """
        closes = [float(b.close) for b in self.BARS]
        strategy = OracleStrategy(self.BARS, cheat=False)
        run(strategy, self.BARS)

        assert len(strategy.last_seen) == len(closes)
        for i, seen in enumerate(strategy.last_seen):
            assert seen == pytest.approx(closes[i]), (
                f"第 {i} 根看到的最新收盘价是 {seen},应当是当根的 {closes[i]}"
            )
            if i + 1 < len(closes):
                assert seen != pytest.approx(closes[i + 1]), "看到了下一根 —— 未来函数"

    def test_history_length_grows_by_one_per_bar(self) -> None:
        """游标每根恰好推进一格。多推一格就是未来函数,少推一格是数据延迟。"""
        strategy = OracleStrategy(self.BARS, cheat=False)
        run(strategy, self.BARS)

        # lookback=5,所以前 5 根长度依次 1..5,之后恒为 5
        assert strategy.history_lengths[:5] == [1, 2, 3, 4, 5]
        assert set(strategy.history_lengths[5:]) == {5}


class TestStructuralTruncation:
    """直接针对 `HistoryView` 的截断行为,不经过完整回测。"""

    @staticmethod
    def _view(cursor: int):  # type: ignore[no-untyped-def]
        from app.backtest.context import HistoryView

        bars = random_walk(n=50)
        panel = SymbolPanel.from_klines(bars)
        return HistoryView({BTC: panel}, {BTC: cursor}, T0), bars

    def test_never_returns_more_than_the_cursor(self) -> None:
        view, bars = self._view(cursor=10)
        data = view(BTC, "close", lookback=1000)

        assert len(data) == 10, "lookback 再大也不能越过游标"
        assert float(data[-1]) == pytest.approx(float(bars[9].close))

    def test_lookback_beyond_history_returns_shorter_array_not_padding(self) -> None:
        """越界返回**更短的数组**,而不是补 NaN 或向未来借值。"""
        view, _ = self._view(cursor=3)
        assert len(view(BTC, "close", lookback=100)) == 3

    def test_returned_array_is_read_only(self) -> None:
        """只读:策略无法改写共享面板去污染别的标的或后续 bar。"""
        view, _ = self._view(cursor=10)
        data = view(BTC, "close", lookback=5)

        with pytest.raises(ValueError):
            data[0] = 1.0

    def test_unknown_symbol_returns_empty_not_error(self) -> None:
        """标的不在面板里(例如尚未上市)返回空数组 —— 策略用 len() 判断即可。"""
        view, _ = self._view(cursor=10)
        assert len(view("NOPE/USDT:USDT", "close", lookback=5)) == 0

    def test_cursor_beyond_panel_raises_rather_than_returning_future(self) -> None:
        """游标越界是**引擎内部错误**,必须炸掉而不是悄悄返回更多数据。"""
        from app.backtest.context import LookaheadError

        view, _ = self._view(cursor=999)
        with pytest.raises(LookaheadError):
            view(BTC, "close", lookback=5)

    def test_zero_cursor_returns_nothing(self) -> None:
        """第一根 bar 之前什么都看不到,而不是看到全部历史。"""
        view, _ = self._view(cursor=0)
        assert len(view(BTC, "close", lookback=10)) == 0

    def test_rejects_unknown_field(self) -> None:
        view, _ = self._view(cursor=10)
        with pytest.raises(KeyError):
            view(BTC, "not_a_field", lookback=5)

    def test_rejects_non_positive_lookback(self) -> None:
        view, _ = self._view(cursor=10)
        with pytest.raises(ValueError):
            view(BTC, "close", lookback=0)
        with pytest.raises(ValueError):
            view(BTC, "close", lookback=-5)

    def test_ordering_is_oldest_to_newest(self) -> None:
        """末位是最新 —— 顺序搞反会让所有指标计算方向颠倒。"""
        view, bars = self._view(cursor=10)
        data = view(BTC, "close", lookback=3)

        assert float(data[0]) == pytest.approx(float(bars[7].close))
        assert float(data[-1]) == pytest.approx(float(bars[9].close))
