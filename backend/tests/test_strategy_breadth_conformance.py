"""一致性检查:**每个注册的策略,`top_n` 都必须真的能控制持仓宽度。**

**这条测试是照着一个真实 bug 补的。** `FundingCarry` 的打分来自外部注入的
`self._rates`,而不是 `ctx.universe`;`update_rates()` 又是整个替换而不是合并,
于是它每个时刻只"知道"刚结算的那两三个合约。后果:**标的池 16 个、`top_n`
设成 1/3/5,每次调仓的非零持仓数中位数都是 2** —— 参数看起来能调,实际是个
摆设,而回测结果看上去完全正常。

**判据不是"必须恰好持有 top_n 个"。** 那样会冤枉一批合理行为:趋势过滤类
策略会主动剔除不合格的候选,预热不足的标的也拿不到分。真正失守的那条性质是
**"把 top_n 调大,实际持仓宽度要跟着变大"** —— 这一条对每个策略都该成立,
也正是那个 bug 违反的。

覆盖范围随注册表自动扩大:新加的策略无需改这个文件就会被检查到。
"""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.backtest.context import Context, SymbolPanel
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode
from app.domain.market_data import FundingRate
from app.engine.account import Account
from app.strategies.registry import build_strategy, list_strategies, params_schema
from app.strategies.rotation import RotationStrategy
from tests.test_rotation import HOUR, T0, spec, trending_bars

SYMBOLS: list[str] = [f"{c}/USDT:USDT" for c in "ABCDEFGH"]
#: 八个标的、漂移各不相同 —— 排序稳定,不会因为并列而让宽度随机变化。
DRIFTS: list[float] = [0.005, 0.004, 0.003, 0.001, -0.001, -0.003, -0.004, -0.005]

#: 默认 1600 根小时线 ≈ 66 天。**趋势过滤类策略要的是日线**
#: (`trend_period="1d"`, `trend_lookback=20`),400 根小时线只有 16 天,
#: 过滤器会把所有候选都刷掉、一个仓位都开不出来——那不是策略有问题,
#: 是 fixture 太短。


def _run(strategy_key: str, top_n: int, n: int = 1600):
    bars = {
        s: trending_bars(n, 100.0, d, seed=2000 + i)
        for i, (s, d) in enumerate(zip(SYMBOLS, DRIFTS, strict=True))
    }
    listings = {s: Listing(symbol=s, listed_at=T0) for s in SYMBOLS}

    # **资金费必须给齐。** `FundingCarry` 的打分完全来自资金费;不给的话它
    # 一个候选都排不出来,这条测试就变成了"两次都持有 0 个",恒真而无意义。
    # 刻意让不同标的的结算时刻**错开**——那正是真实交易所的样子,也正是
    # 那个 bug 的触发条件。
    funding = {
        s: [
            FundingRate(funding_time=T0 + timedelta(hours=h + i), rate=Decimal(str(-0.0001 * (i + 1))))
            for h in range(0, n - 8, 8)
        ]
        for i, s in enumerate(SYMBOLS)
    }
    timeline = list(build_timeline(bars, listings, HOUR, funding=funding))
    panels = {s: SymbolPanel.from_klines(bars[s]) for s in SYMBOLS}

    # **按各策略自己的 schema 传参**,不能统一塞一份。`funding_carry` 就没有
    # `lookback`,硬传会被注册表直接拒掉(它对未知参数是报错而不是忽略——
    # 那是对的,静默忽略才可怕)。
    supported = set(params_schema(strategy_key))
    overrides: dict[str, object] = {"top_n": top_n}
    if "lookback" in supported:
        overrides["lookback"] = 20
    strategy = build_strategy(strategy_key, overrides)
    engine = BacktestEngine(
        {s: spec(s) for s in SYMBOLS},
        Account(wallet_balance=Decimal(10_000_000), margin_mode=MarginMode.CROSS),
        strategy,
        BacktestConfig(),
        panels=panels,
    )
    engine.run(timeline)
    widths = [
        sum(1 for _, w in plan.target_weights.items() if w != 0)
        for _, plan in strategy.plans
    ]
    return max(widths, default=0)


@pytest.mark.parametrize("key", [d.key for d in list_strategies()])
def test_top_n_actually_controls_breadth(key: str) -> None:
    """把 `top_n` 从 2 调到 6,实际持仓宽度必须跟着变大。

    只比"最大宽度"而不是中位数:有些策略在预热期或过滤条件不满足时会持有
    更少,那是合理的;但**它至少要在某一次调仓上真的用上更大的 top_n**。
    """
    narrow = _run(key, top_n=2)
    wide = _run(key, top_n=6)

    assert narrow > 0, f"{key} 在 top_n=2 时一个仓位都没开,这条测试测不出东西"
    assert wide > narrow, (
        f"{key}:top_n 从 2 调到 6,最大持仓宽度只从 {narrow} 变成 {wide} —— "
        "这个参数没有真正生效"
    )


class TestNeverTradedIsReported:
    """**一笔都没成交的回测必须自己喊出来。**

    这种回测所有绩效指标都是初始资金的常数(收益 0、回撤 0、夏普算不出来),
    看起来不像出错,倒像是"这个策略很保守"—— 而真相往往是执行配置把它整个
    憋死了。

    最容易撞上的一种在 `RotationStrategy.maker_offset_bps` 的文档字符串里
    就写着:挂限价单而 `limit_resting_bars` 是 0,限价单在下一根开盘价上不能
    立即成交就被撤掉。实测 `maker_offset_bps=5` + `limit_resting_bars=0`
    → **成交 0 笔、降级注记 0 条**,系统一言不发。
    """

    def _degradations(self, maker_bps: int | None, resting: int) -> list[str]:
        bars = {
            s: trending_bars(1600, 100.0, 0.0005 * (4 - i), seed=2000 + i)
            for i, s in enumerate(SYMBOLS)
        }
        listings = {s: Listing(symbol=s, listed_at=T0) for s in SYMBOLS}
        timeline = list(build_timeline(bars, listings, HOUR))
        panels = {s: SymbolPanel.from_klines(bars[s]) for s in SYMBOLS}
        overrides: dict[str, object] = {"top_n": 3, "lookback": 20}
        if maker_bps is not None:
            overrides["maker_offset_bps"] = maker_bps
        engine = BacktestEngine(
            {s: spec(s) for s in SYMBOLS},
            Account(wallet_balance=Decimal(1_000_000), margin_mode=MarginMode.CROSS),
            build_strategy("momentum_rotation", overrides),
            BacktestConfig(limit_resting_bars=resting),
            panels=panels,
        )
        result = engine.run(timeline)
        return list(result.degradations), len(result.fills)

    def test_maker_orders_that_can_never_rest_are_called_out(self) -> None:
        degradations, fills = self._degradations(5, 0)
        assert fills == 0, "这条测试的前提是一笔都没成交"
        joined = "\n".join(degradations)
        assert "一笔成交都没有" in joined
        # 光说"没成交"不够 —— 得指出最可能的原因,否则读的人无从下手。
        assert "limit_resting_bars" in joined

    def test_a_normal_backtest_says_nothing(self) -> None:
        degradations, fills = self._degradations(None, 0)
        assert fills > 0
        assert not any("一笔成交都没有" in d for d in degradations)

    def test_a_strategy_that_never_ordered_is_not_accused(self) -> None:
        """**"零成交"和"零下单"是两回事。** 一个信号一直不满足、从头到尾没给出
        过目标权重的策略,零成交是它自己的决定,不是执行配置把它憋死了 ——
        对它报"一笔成交都没有"只会变成噪声。

        (这条是补上来的:把那个前提去掉之后,原有的测试一条都没红。)
        """

        class NeverRanks(RotationStrategy):
            top_n = 3

            def rank(self, ctx: Context) -> dict[str, float]:
                return {}

        bars = {
            s: trending_bars(400, 100.0, 0.001, seed=3000 + i)
            for i, s in enumerate(SYMBOLS)
        }
        listings = {s: Listing(symbol=s, listed_at=T0) for s in SYMBOLS}
        timeline = list(build_timeline(bars, listings, HOUR))
        panels = {s: SymbolPanel.from_klines(bars[s]) for s in SYMBOLS}
        engine = BacktestEngine(
            {s: spec(s) for s in SYMBOLS},
            Account(wallet_balance=Decimal(1_000_000), margin_mode=MarginMode.CROSS),
            NeverRanks(),
            BacktestConfig(),
            panels=panels,
        )
        result = engine.run(timeline)

        assert not result.fills
        assert not any("一笔成交都没有" in d for d in result.degradations)

    def test_giving_the_orders_time_to_rest_silences_it(self) -> None:
        degradations, fills = self._degradations(5, 3)
        assert fills > 0
        assert not any("一笔成交都没有" in d for d in degradations)


def test_no_dead_config_fields_on_backtest_config() -> None:
    """`BacktestConfig` 的每个字段都必须真的被读到。

    **删掉 `missing_data_threshold` 之后补的这条。** 那个字段从最初一次提交
    起就躺在配置里:有默认值(0.05)、没有文档字符串(这个 dataclass 里其余
    每个字段都写了长长的说明,只有它是光的)、**全仓库零处读取**。

    这种字段比没有更糟:读代码的人看到 `missing_data_threshold = 0.05`,
    合理地以为引擎有一道"缺数据超过 5% 就拦下"的闸,而那道闸根本不存在。
    真正的缺数据报告在 `app/services/coverage.py`,走的是降级注记。
    """
    import re
    from pathlib import Path

    source = Path(__file__).parent.parent / "app" / "backtest" / "engine.py"
    text = source.read_text()
    body = re.search(r"class BacktestConfig:(.*?)\n\n\n", text, re.DOTALL)
    assert body is not None, "找不到 BacktestConfig 的定义,这条测试需要更新"
    fields = re.findall(r"^    (\w+): ", body.group(1), re.MULTILINE)
    assert fields, "一个字段都没扫到 —— 匹配规则有问题"

    app_root = Path(__file__).parent.parent / "app"
    everything = "\n".join(
        p.read_text() for p in app_root.rglob("*.py") if p.name != "__init__.py"
    )
    dead = [
        f for f in fields
        # 声明本身不算"被读到";找的是 `config.x` / `self.config.x` 这类取值。
        if f"config.{f}" not in everything
    ]
    assert not dead, (
        f"这些字段声明了却没有任何地方读:{'、'.join(dead)}。"
        "配置里躺着一个不起作用的开关,比没有这个开关更糟 —— "
        "读代码的人会以为它管着什么。"
    )
