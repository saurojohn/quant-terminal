"""多周期视图(`HistoryView.resampled`)。

**在这之前,一个策略只能看到它自己那一个周期。** "只在日线趋势向上时才做多"
这类最常见的多周期规则,在 1h 回测里根本写不出来——`ctx.history` 唯一的取数
路径按基础周期返回,没有第二个入口。

**多周期不是靠再读一份数据实现的,是从已经截断过的窗口聚出来的。** 再从
数据库读一份日线,就要另建一套时间轴、另推一组游标,而"日线游标推早了一格"
是一条全新的、和现有防线无关的未来函数路径。从 `[:cursor]` 聚合则在结构上
不可能看到未来。

本文件最要紧的两组:

  - `TestOnlyCompletedBuckets` —— 走到一半的日线桶必须丢掉。它的
    high/low/close 会在这一天里反复变,按它算的信号悄悄用上了当天后面的走势。
  - `TestGapsDoNotMisalign` —— 按时间戳分桶,不按根数切。每 24 根算一天
    在有数据缺口时会整段错位,而且没有任何提示。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest

from app.backtest.context import HistoryView, SymbolPanel
from app.domain.market_data import Kline

T0 = datetime(2026, 1, 1, tzinfo=UTC)   # 周四,UTC 零点
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def hourly(count: int, start: datetime = T0, *, skip: set[int] | None = None) -> list[Kline]:
    """`count` 根 1h bar。收盘价 = 距 T0 的小时数,便于一眼对出聚合结果。"""
    skipped = skip or set()
    bars = []
    for i in range(count):
        if i in skipped:
            continue
        p = Decimal(i)
        bars.append(
            Kline(
                open_time=start + i * HOUR,
                open=p, high=p + Decimal("0.5"), low=p - Decimal("0.5"), close=p,
                volume=Decimal(1), quote_volume=Decimal(10), trades=1,
            )
        )
    return bars


def view(bars: list[Kline], cursor: int | None = None, now: datetime | None = None) -> HistoryView:
    panel = SymbolPanel.from_klines(bars)
    n = len(bars) if cursor is None else cursor
    # `now` 默认取"最后一根可见 bar 的收盘时刻",与引擎里一致。
    resolved_now = now if now is not None else bars[n - 1].open_time + HOUR
    return HistoryView({BTC: panel}, {BTC: n}, resolved_now)


class TestBasicResampling:
    def test_four_hourly_bars_become_one_four_hour_bar(self) -> None:
        v = view(hourly(8))    # T0..T0+7h,now = T0+8h
        assert v.resampled(BTC, "4h", "close", lookback=2).tolist() == [3.0, 7.0]

    def test_open_takes_the_first_high_the_max_low_the_min(self) -> None:
        v = view(hourly(8))
        assert v.resampled(BTC, "4h", "open", lookback=1).tolist() == [4.0]
        assert v.resampled(BTC, "4h", "high", lookback=1).tolist() == [7.5]
        assert v.resampled(BTC, "4h", "low", lookback=1).tolist() == [3.5]

    def test_volume_is_summed_not_averaged(self) -> None:
        """成交量聚合成"这四小时一共成交了多少",不是"平均每小时多少"
        ——冲击成本模型拿它当分母,取平均会把流动性低估四倍。"""
        v = view(hourly(8))
        assert v.resampled(BTC, "4h", "quote_volume", lookback=1).tolist() == [40.0]

    def test_it_returns_ascending_order_newest_last(self) -> None:
        # 和 `__call__` 同一个约定;两者顺序不一致会是最难查的一类 bug。
        values = view(hourly(24)).resampled(BTC, "4h", "close", lookback=3).tolist()
        assert values == sorted(values)

    def test_a_short_history_returns_a_shorter_array(self) -> None:
        """不补 NaN、也不向未来借数据——与 `__call__` 同一条规则。"""
        assert len(view(hourly(6)).resampled(BTC, "4h", "close", lookback=10)) == 1

    def test_daily_buckets_align_to_utc_midnight(self) -> None:
        v = view(hourly(48))    # 整整两天
        assert v.resampled(BTC, "1d", "close", lookback=2).tolist() == [23.0, 47.0]


class TestOnlyCompletedBuckets:
    """**走到一半的桶必须丢掉。**"""

    def test_a_partial_bucket_is_excluded(self) -> None:
        # 6 根 1h:第一个 4h 桶完整(0-3),第二个只走了一半(4-5)。
        v = view(hourly(6))
        assert v.resampled(BTC, "4h", "close", lookback=5).tolist() == [3.0]

    def test_the_bucket_becomes_visible_the_moment_it_closes(self) -> None:
        """判据不损失新鲜度:一天最后一根 1h bar 收在次日 00:00,那一刻
        `bucket_of(now)` 已经落到新的一天,刚过完的这天当场可见。"""
        v = view(hourly(24))    # T0..T0+23h,now = T0+24h = 次日零点
        assert v.resampled(BTC, "1d", "close", lookback=1).tolist() == [23.0]

    def test_one_bar_earlier_the_day_is_not_yet_visible(self) -> None:
        bars = hourly(24)
        v = view(bars, cursor=23)   # 最后可见的是 22:00 那根,now = 23:00
        assert v.resampled(BTC, "1d", "close", lookback=1).tolist() == []

    def test_an_incomplete_bucket_never_leaks_through_a_large_lookback(self) -> None:
        # 要 100 个桶,可用的桶不够——不能因为"凑不够"就把半截桶算进来。
        v = view(hourly(30))
        values = v.resampled(BTC, "1d", "close", lookback=100).tolist()
        assert values == [23.0]


class TestGapsDoNotMisalign:
    """**按时间戳分桶,不按根数切。**"""

    def test_a_missing_bar_does_not_shift_the_bucket_boundary(self) -> None:
        # 缺掉第 2 根(T0+2h)。按根数每 4 根切一天/一桶的写法,从这里
        # 开始后面每个桶都会错位一格,而且没有任何提示。
        v = view(hourly(8, skip={2}))
        # 第一个 4h 桶只剩 0/1/3 三根,收盘仍是 3;第二个桶原样 4..7。
        assert v.resampled(BTC, "4h", "close", lookback=2).tolist() == [3.0, 7.0]

    def test_an_entirely_missing_bucket_is_simply_absent(self) -> None:
        """整个桶都没有数据时,它不出现在结果里——**不能拿相邻桶的值补一根
        实际不存在的 bar**。"""
        bars = hourly(4) + hourly(4, start=T0 + 8 * HOUR)
        v = HistoryView({BTC: SymbolPanel.from_klines(bars)}, {BTC: len(bars)}, T0 + 12 * HOUR)
        values = v.resampled(BTC, "4h", "close", lookback=3).tolist()
        assert len(values) == 2, "中间那个空桶不该被凭空造出来"


class TestNoLookahead:
    """**这是整件事的前提。** 聚合只能作用在已经截断过的窗口上。"""

    def test_bars_after_the_cursor_are_invisible(self) -> None:
        # 面板里有四天,游标停在第一天结束。
        #
        # **第二天的数据不足以测出这件事。** 此刻 `now` 正落在第二天,那一天
        # 本来就会被"丢掉未完成的桶"那一条过滤掉——把扫描起点从游标改成面板
        # 长度,这条测试照样绿。必须让面板里存在**第三天以后**的数据:那些桶
        # 既不是当前桶、也不该可见,漏进来会直接顶掉正确答案。
        v = view(hourly(96), cursor=24, now=T0 + 24 * HOUR)
        assert v.resampled(BTC, "1d", "close", lookback=5).tolist() == [23.0]

    def test_the_result_never_changes_when_future_bars_are_appended(self) -> None:
        """同一个游标下,面板里有没有后面的数据,结果必须一模一样。"""
        short = view(hourly(24), cursor=24)
        long_ = view(hourly(240), cursor=24, now=T0 + 24 * HOUR)
        assert (
            short.resampled(BTC, "1d", "close", lookback=3).tolist()
            == long_.resampled(BTC, "1d", "close", lookback=3).tolist()
        )

    def test_a_cursor_beyond_the_panel_is_an_engine_bug_not_a_silent_clamp(self) -> None:
        from app.backtest.context import LookaheadError

        v = HistoryView({BTC: SymbolPanel.from_klines(hourly(4))}, {BTC: 99}, T0 + 4 * HOUR)
        with pytest.raises(LookaheadError):
            v.resampled(BTC, "1d", "close")

    def test_a_bucket_straddling_the_cursor_is_clipped_to_the_cursor(self) -> None:
        """**桶跨在游标上时,游标之后那几根一根都不能进聚合。**

        整点等距的数据里这种情况碰不到:桶跨着游标时,它必然就是 `now` 所在
        的那个未完成桶,已经被丢掉了。但 bar 间距一旦不规整——补录的 K 线、
        交易所重发的重复 K 线——就跨得出来:下面 01:30 那根和 01:00 同属一个
        2h 桶,却排在游标之后。

        少了那一句 `min(..., cursor)`,它会被算进这个桶的最高价里,而它是
        游标之后的数据。这条测试是**在还原防护时发现原本没测到才补的**。
        """
        prices = [100.0, 101.0, 999.0, 103.0]      # 999 是那根越界的 01:30
        times = [T0, T0 + HOUR, T0 + timedelta(minutes=90), T0 + 2 * HOUR]
        bars = [
            Kline(open_time=t, open=Decimal(str(v)), high=Decimal(str(v)),
                  low=Decimal(str(v)), close=Decimal(str(v)),
                  volume=Decimal(1), quote_volume=Decimal(1))
            for t, v in zip(times, prices, strict=True)
        ]
        # 游标 = 2:只有 00:00 与 01:00 可见;now = 02:00 已经进了下一个 2h 桶。
        v = HistoryView({BTC: SymbolPanel.from_klines(bars)}, {BTC: 2}, T0 + 2 * HOUR)

        assert v.resampled(BTC, "2h", "high", lookback=1).tolist() == [101.0]
        assert v.resampled(BTC, "2h", "close", lookback=1).tolist() == [101.0]
        assert v.resampled(BTC, "2h", "volume", lookback=1).tolist() == [2.0]

    def test_the_returned_array_is_readonly(self) -> None:
        values = view(hourly(8)).resampled(BTC, "4h", "close", lookback=1)
        with pytest.raises(ValueError):
            values[0] = 999.0


class TestArgumentChecking:
    def test_an_unknown_field_is_rejected(self) -> None:
        with pytest.raises(KeyError):
            view(hourly(8)).resampled(BTC, "4h", "vwap")

    def test_a_non_positive_lookback_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            view(hourly(8)).resampled(BTC, "4h", "close", lookback=0)

    def test_an_unknown_period_is_rejected_rather_than_guessed(self) -> None:
        with pytest.raises(ValueError):
            view(hourly(8)).resampled(BTC, "4 hours", "close")

    def test_an_unknown_symbol_returns_empty(self) -> None:
        assert len(view(hourly(8)).resampled("NOPE/USDT:USDT", "4h", "close")) == 0

    def test_weekly_buckets_work_too(self) -> None:
        """`1w` 走 ISO 周编号而不是"从起点数 7 天"——周界固定在周一,
        与回测起点无关(与 `bucket_of` 同一条规则)。"""
        # T0 是周四;往前推到周一才凑得出完整的一周。
        monday = datetime(2025, 12, 29, tzinfo=UTC)
        v = view(hourly(24 * 14, start=monday))
        assert len(v.resampled(BTC, "1w", "close", lookback=5)) == 2


class TestMissingData:
    def test_a_bucket_that_is_all_nan_stays_nan(self) -> None:
        """整桶缺数据时给 NaN,不往前借上一个桶的值——借来的是一根实际
        不存在的 bar,策略无从分辨。"""
        bars = [
            Kline(open_time=T0 + i * HOUR, open=Decimal(1), high=Decimal(1),
                  low=Decimal(1), close=Decimal(1))
            for i in range(4)
        ]
        v = HistoryView({BTC: SymbolPanel.from_klines(bars)}, {BTC: 4}, T0 + 4 * HOUR)
        # 这些 bar 没有 volume —— 面板里是 NaN。
        assert np.isnan(v.resampled(BTC, "4h", "volume", lookback=1)[0])

    def test_close_skips_trailing_nans_within_a_bucket(self) -> None:
        """桶里最后几根缺数据时,收盘取**最后一根有数据的**,而不是 NaN
        ——整个桶因此变成 NaN 会让一次零星缺失吃掉一整天的信号。"""
        bars = [
            Kline(open_time=T0, open=Decimal(1), high=Decimal(1), low=Decimal(1),
                  close=Decimal(1), volume=Decimal(5), quote_volume=Decimal(5)),
            Kline(open_time=T0 + HOUR, open=Decimal(2), high=Decimal(2), low=Decimal(2),
                  close=Decimal(2), volume=None, quote_volume=None),
        ]
        v = HistoryView({BTC: SymbolPanel.from_klines(bars)}, {BTC: 2}, T0 + 2 * HOUR)
        assert v.resampled(BTC, "2h", "volume", lookback=1).tolist() == [5.0]


class TestTrendFilteredMomentum:
    """用上多周期视图的内置策略。**功能只有被够得着才算做完**——多周期视图
    本身是个纯函数,没有一个策略用它的话,它在产品里等于不存在。"""

    def _ctx(self, closes: dict[str, list[float]], now: datetime):
        from app.backtest.context import BarView, Context, PortfolioView
        from app.domain.enums import MarginMode
        from app.engine.account import Account

        panels, cursors, specs, marks = {}, {}, {}, {}
        for symbol, series in closes.items():
            bars = [
                Kline(
                    open_time=T0 + i * HOUR,
                    open=Decimal(str(v)), high=Decimal(str(v)),
                    low=Decimal(str(v)), close=Decimal(str(v)),
                    volume=Decimal(1), quote_volume=Decimal(1), trades=1,
                )
                for i, v in enumerate(series)
            ]
            panels[symbol] = SymbolPanel.from_klines(bars)
            cursors[symbol] = len(bars)
            marks[symbol] = Decimal(str(series[-1]))
        account = Account(wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS)
        return Context(
            now=now, universe=sorted(closes), tradable=frozenset(closes),
            bars=BarView({s: None for s in closes}),
            history=HistoryView(panels, cursors, now),
            portfolio=PortfolioView(account, specs, marks),
            account=account, specs=specs, marks=marks,
        )

    def test_an_uptrending_symbol_is_scored(self) -> None:
        from app.strategies.examples import TrendFilteredMomentum

        strategy = TrendFilteredMomentum()
        strategy.lookback = 24
        strategy.trend_lookback = 3
        # 30 天单调上涨的 1h 序列
        rising = [100.0 + i for i in range(24 * 30)]
        ctx = self._ctx({BTC: rising}, T0 + len(rising) * HOUR)
        assert BTC in strategy.rank(ctx)

    @staticmethod
    def _falling_with_a_tail_rally() -> list[float]:
        """长期下跌,但最后 24 小时急拉——基础周期动量为正、日线趋势向下。"""
        series = [1000.0 - i for i in range(24 * 30)]
        series[-24:] = [float(series[-25] + 5 * j) for j in range(1, 25)]
        return series

    def test_a_downtrending_symbol_is_filtered_out_despite_recent_strength(self) -> None:
        """**这才是这个策略的意义。** 最近 24 小时涨得很凶,但日线趋势
        向下——基础周期的动量分很高,过滤器仍然把它拦下。"""
        from app.strategies.examples import TrendFilteredMomentum

        strategy = TrendFilteredMomentum()
        strategy.lookback = 24
        strategy.trend_lookback = 20
        series = self._falling_with_a_tail_rally()
        ctx = self._ctx({BTC: series}, T0 + len(series) * HOUR)

        closes = ctx.history(BTC, "close", lookback=24)
        assert closes[-1] > closes[0], "构造有误:基础周期动量应当是正的"
        assert BTC not in strategy.rank(ctx), "日线趋势向下,不该给分"

    def test_a_short_trend_lookback_lets_one_strong_day_flip_the_filter(self) -> None:
        """**同一段行情,`trend_lookback` 取 5 就过得去。** 这不是 bug,是
        "收盘价高于自己的 N 日均线"这条判据本身的性质:N 越小,一天的急拉
        越容易把最新收盘顶到均线之上。

        写成一条测试是为了把它钉住——不知道这件事的人看到"下跌趋势里居然
        给了分"会去改过滤逻辑,而该改的是参数。
        """
        from app.strategies.examples import TrendFilteredMomentum

        strategy = TrendFilteredMomentum()
        strategy.lookback = 24
        strategy.trend_lookback = 5
        series = self._falling_with_a_tail_rally()
        ctx = self._ctx({BTC: series}, T0 + len(series) * HOUR)
        assert BTC in strategy.rank(ctx)

    def test_insufficient_higher_timeframe_history_scores_nothing(self) -> None:
        """高周期预热不够就不给分——否则过滤器在回测最初一段形同虚设,
        而那一段会被后面几百根 bar 的表现盖过去,没人会发现。"""
        from app.strategies.examples import TrendFilteredMomentum

        strategy = TrendFilteredMomentum()
        strategy.lookback = 24
        strategy.trend_lookback = 20
        short = [100.0 + i for i in range(24 * 3)]   # 只有 3 天
        ctx = self._ctx({BTC: short}, T0 + len(short) * HOUR)
        assert strategy.rank(ctx) == {}
