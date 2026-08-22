"""因子查询与选股 REST API(Task 29)。

只测 HTTP 层的接线、组合条件逻辑与校验——因子公式本身已经在
`test_factors.py` 用手算值验证过,不在这里重复断言具体数值,只验证
"筛选条件真的按预期筛掉了/留下了标的"这件事本身。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.factors import _session
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import Kline
from app.main import app
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
EXCHANGE = "gateio"
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
SOL = "SOL/USDT:USDT"


def make_instrument(symbol: str) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange=EXCHANGE, symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


def bar(i: int, close: float) -> Kline:
    p = Decimal(str(close))
    return Kline(open_time=T0 + i * HOUR, open=p, high=p, low=p, close=p, volume=Decimal(100), quote_volume=p * 100, trades=1)


async def _seed_symbol(session: AsyncSession, symbol: str, closes: list[float]) -> int:
    ids = await InstrumentRepository(session).upsert_many([make_instrument(symbol)])
    await MarketDataRepository(session).upsert_klines(
        ids[symbol], "1h", [bar(i, c) for i, c in enumerate(closes)]
    )
    await session.commit()
    return ids[symbol]


@pytest.fixture
async def client(db_session: AsyncSession):
    async def override() -> AsyncSession:
        return db_session

    app.dependency_overrides[_session] = override
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(_session, None)


def _members(*symbols: str) -> list[dict]:
    return [{"exchange": EXCHANGE, "symbol": s} for s in symbols]


class TestListFactors:
    async def test_lists_at_least_seven_factors(self, client: AsyncClient) -> None:
        response = await client.get("/api/factors")
        assert response.status_code == 200
        assert len(response.json()) >= 7


class TestGetInstrumentFactors:
    async def test_unknown_instrument_is_404(self, client: AsyncClient) -> None:
        response = await client.get("/api/factors/999999999")
        assert response.status_code == 404

    async def test_unknown_factor_name_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        instrument_id = await _seed_symbol(db_session, BTC, [100.0] * 10)
        response = await client.get(
            f"/api/factors/{instrument_id}", params={"factor_name": "does_not_exist"}
        )
        assert response.status_code == 422

    async def test_returns_the_latest_value_per_factor_when_no_name_given(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        # 8 根:momentum_7 刚好够算(lookback=7 需要 8 根),但其余大 lookback
        # 的因子(momentum_60 等)算不出来——只应该看到能算的那些。
        instrument_id = await _seed_symbol(db_session, BTC, [100.0 + i for i in range(8)])
        ts = (T0 + 7 * HOUR).isoformat()

        preview = await client.post(
            "/api/screener",
            json={"members": _members(BTC), "ts": ts, "conditions": []},
        )
        assert preview.status_code == 200  # 触发一次因子计算落库

        response = await client.get(f"/api/factors/{instrument_id}", params={"end": ts})
        assert response.status_code == 200
        body = response.json()
        assert body["exchange"] == EXCHANGE
        assert body["symbol"] == BTC
        names = {v["factor_name"] for v in body["values"]}
        assert "momentum_7" in names
        assert "momentum_60" not in names, "数据不够的因子不该出现在结果里"


class TestScreener:
    async def test_requires_universe_id_or_members(self, client: AsyncClient) -> None:
        response = await client.post("/api/screener", json={"conditions": []})
        assert response.status_code == 422

    async def test_unknown_factor_in_condition_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0] * 10)
        response = await client.post(
            "/api/screener",
            json={"members": _members(BTC), "conditions": [{"factor_name": "not_a_factor", "op": "gt", "threshold": 0}]},
        )
        assert response.status_code == 422

    async def test_unknown_factor_in_sort_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0] * 10)
        response = await client.post(
            "/api/screener",
            json={"members": _members(BTC), "sort": {"factor_name": "not_a_factor"}},
        )
        assert response.status_code == 422

    async def test_threshold_condition_filters_correctly(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """BTC 8 根内涨了 7%(momentum_7 > 0),ETH 跌了——只有 BTC 该通过
        "momentum_7 > 0" 这条条件。
        """
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(8)])
        await _seed_symbol(db_session, ETH, [100.0 - i for i in range(8)])
        ts = (T0 + 7 * HOUR).isoformat()

        response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC, ETH), "ts": ts,
                "conditions": [{"factor_name": "momentum_7", "op": "gt", "threshold": 0}],
            },
        )
        assert response.status_code == 200
        body = response.json()
        symbols = {r["symbol"] for r in body["results"]}
        assert symbols == {BTC}
        assert body["total"] == 1

    async def test_quantile_condition_filters_correctly(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """三个标的,涨幅递增(SOL < ETH < BTC)——只要动量排名前 34% 的,
        应该只剩 BTC(横截面 3 个标的时,rank_pct=1.0 是唯一 >= 0.67 的)。
        """
        await _seed_symbol(db_session, BTC, [100.0 + 3 * i for i in range(8)])
        await _seed_symbol(db_session, ETH, [100.0 + i for i in range(8)])
        await _seed_symbol(db_session, SOL, [100.0 - i for i in range(8)])
        ts = (T0 + 7 * HOUR).isoformat()

        response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC, ETH, SOL), "ts": ts,
                "conditions": [{"factor_name": "momentum_7", "min_quantile": 0.67}],
            },
        )
        assert response.status_code == 200
        symbols = {r["symbol"] for r in response.json()["results"]}
        assert symbols == {BTC}

    async def test_or_logic_widens_the_match(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(8)])   # 涨
        await _seed_symbol(db_session, ETH, [100.0 - i for i in range(8)])   # 跌
        ts = (T0 + 7 * HOUR).isoformat()

        # AND:没有标的能同时"涨"和"跌"——结果应为空。
        and_response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC, ETH), "ts": ts, "logic": "and",
                "conditions": [
                    {"factor_name": "momentum_7", "op": "gt", "threshold": 0},
                    {"factor_name": "momentum_7", "op": "lt", "threshold": 0},
                ],
            },
        )
        assert and_response.json()["total"] == 0

        # OR:涨的和跌的都能各自满足其中一条——两个都该留下。
        or_response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC, ETH), "ts": ts, "logic": "or",
                "conditions": [
                    {"factor_name": "momentum_7", "op": "gt", "threshold": 0},
                    {"factor_name": "momentum_7", "op": "lt", "threshold": 0},
                ],
            },
        )
        assert or_response.json()["total"] == 2

    async def test_sort_orders_by_the_requested_factor(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0 + 5 * i for i in range(8)])
        await _seed_symbol(db_session, ETH, [100.0 + i for i in range(8)])
        ts = (T0 + 7 * HOUR).isoformat()

        response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC, ETH), "ts": ts,
                "sort": {"factor_name": "momentum_7", "descending": True},
            },
        )
        symbols = [r["symbol"] for r in response.json()["results"]]
        assert symbols == [BTC, ETH]

    async def test_pagination(self, client: AsyncClient, db_session: AsyncSession) -> None:
        for i, symbol in enumerate([BTC, ETH, SOL]):
            await _seed_symbol(db_session, symbol, [100.0 + i for _ in range(8)])
        ts = (T0 + 7 * HOUR).isoformat()

        page1 = await client.post(
            "/api/screener", json={"members": _members(BTC, ETH, SOL), "ts": ts, "page": 1, "page_size": 2}
        )
        page2 = await client.post(
            "/api/screener", json={"members": _members(BTC, ETH, SOL), "ts": ts, "page": 2, "page_size": 2}
        )
        assert page1.json()["total"] == 3
        assert len(page1.json()["results"]) == 2
        assert len(page2.json()["results"]) == 1

    async def test_unknown_member_symbol_is_422(self, client: AsyncClient) -> None:
        response = await client.post(
            "/api/screener", json={"members": [{"exchange": EXCHANGE, "symbol": "DOES_NOT/EXIST:USDT"}]}
        )
        assert response.status_code == 422


class TestFactorEval:
    async def test_unknown_factor_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(30)])
        response = await client.post(
            "/api/factor-eval",
            json={
                "factor_name": "not_a_factor", "members": _members(BTC),
                "start": T0.isoformat(), "end": (T0 + 20 * HOUR).isoformat(),
            },
        )
        assert response.status_code == 422

    async def test_start_must_be_before_end(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(30)])
        response = await client.post(
            "/api/factor-eval",
            json={
                "factor_name": "momentum_7", "members": _members(BTC),
                "start": (T0 + 20 * HOUR).isoformat(), "end": T0.isoformat(),
            },
        )
        assert response.status_code == 422

    async def test_runs_a_full_evaluation_and_returns_a_sane_shape(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        for i, symbol in enumerate([BTC, ETH, SOL]):
            closes = [100.0 + (i + 1) * j for j in range(40)]
            await _seed_symbol(db_session, symbol, closes)

        response = await client.post(
            "/api/factor-eval",
            json={
                "factor_name": "momentum_7", "members": _members(BTC, ETH, SOL),
                "start": (T0 + 10 * HOUR).isoformat(), "end": (T0 + 30 * HOUR).isoformat(),
                "sample_interval_hours": 2, "horizon": 1, "n_quantiles": 2,
                "decay_horizons": [1, 2],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["factor_name"] == "momentum_7"
        assert body["ic_summary"]["sample_periods"] > 0
        assert set(body["decay"].keys()) == {"1", "2"}
        assert body["recommended_n_quantiles"] >= 1
        # `ic_series` 是逐点原始序列,不是 `ic_summary` 那种聚合统计——
        # 点数应该等于 `ic_summary.sample_periods`(两者算的是同一批采样点,
        # 只是一个给了均值/CI,一个给了每个点自己的值),不是恰好凑出来的巧合。
        assert len(body["ic_series"]) == body["ic_summary"]["sample_periods"]
        assert all(isinstance(v, float) for v in body["ic_series"].values())

    async def test_degenerate_sample_reports_null_not_nan_or_a_500(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """样本点太少(< 2)或方差为 0 时 `summarize_ic` 会算出 NaN——这不是
        异常路径,是"数据不足以谈显著性"的正常表达。这里断言 API 把它
        序列化成 JSON `null`(不是 500,也不是把 `NaN` 这种非法 JSON token
        直接吐给前端),`ICSummaryOut` 的字段类型必须允许 None 才能做到这点。
        """
        for symbol in [BTC, ETH, SOL]:
            await _seed_symbol(db_session, symbol, [100.0 + i for i in range(30)])

        response = await client.post(
            "/api/factor-eval",
            json={
                "factor_name": "momentum_7", "members": _members(BTC, ETH, SOL),
                "start": (T0 + 10 * HOUR).isoformat(), "end": (T0 + 12 * HOUR).isoformat(),
                "sample_interval_hours": 2, "horizon": 1,
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ic_summary"]["sample_periods"] < 2
        assert body["ic_summary"]["ir"] is None
        assert body["ic_summary"]["t_stat"] is None
        assert body["ic_summary"]["p_value"] is None

    async def test_too_many_sample_points_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0] * 10)
        response = await client.post(
            "/api/factor-eval",
            json={
                "factor_name": "momentum_7", "members": _members(BTC),
                "start": T0.isoformat(), "end": (T0 + 2000 * HOUR).isoformat(),
                "sample_interval_hours": 1,
            },
        )
        assert response.status_code == 422

    async def test_oversized_decay_horizons_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """代码审查发现:`decay_horizons` 之前没有上限——每个持有期都会触发
        一次真实的 IC 计算,`max_length=50` 在校验阶段(422)就拦下。"""
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(30)])
        response = await client.post(
            "/api/factor-eval",
            json={
                "factor_name": "momentum_7", "members": _members(BTC),
                "start": T0.isoformat(), "end": (T0 + 20 * HOUR).isoformat(),
                "decay_horizons": list(range(51)),
            },
        )
        assert response.status_code == 422


class TestScreenerExpression:
    """表达式筛选。旧的结构化条件只能把一个因子和一个常数比,这里测的是
    它表达不出来的那些形状。"""

    async def test_two_factors_compared_against_each_other(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """`momentum_7 > momentum_20` —— **短期动量强于中期**,也就是"触底
        反弹"这一类形态。旧的条件写不出来:右边只能是常数。

        注意这两个因子都是**累计**收益率,所以"m7 > m20"并不等于"在加速"
        ——单调上涨时窗口越长累计涨幅越大,反而是 m20 更高。真正能区分开的
        是走势的拐点:BTC 先跌后拉起(m7=+0.397 > m20=+0.173),ETH 冲高
        回落(m7=-0.030 < m20=+0.077)。
        """
        await _seed_symbol(
            db_session, BTC, [100.0 - i for i in range(33)] + [67.0 + 4 * i for i in range(1, 8)]
        )
        await _seed_symbol(
            db_session, ETH, [100.0 + i for i in range(33)] + [133.0 - 0.7 * i for i in range(1, 8)]
        )
        ts = (T0 + 39 * HOUR).isoformat()

        response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC, ETH), "ts": ts,
                "expression": "momentum_7 > momentum_20",
            },
        )
        assert response.status_code == 200
        assert {r["symbol"] for r in response.json()["results"]} == {BTC}

    async def test_arithmetic_between_factors(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """风险调整后的动量——分母也是一个因子。"""
        # volatility_20 要 21 根以上的 bar 才算得出来(20 个收益率)。
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(40)])
        ts = (T0 + 39 * HOUR).isoformat()

        response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC), "ts": ts,
                # 恒成立与恒不成立各一次,证明这条式子真的被求值了,
                # 而不是碰巧全放行。
                "expression": "momentum_7 / volatility_20 > -99999",
            },
        )
        assert response.status_code == 200
        assert len(response.json()["results"]) == 1

        rejected = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC), "ts": ts,
                "expression": "momentum_7 / volatility_20 > 99999",
            },
        )
        assert rejected.json()["results"] == []

    async def test_nested_boolean_groups(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """`(A and B) or C` —— 旧的全局 `logic` 字段表达不出来的形状。"""
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(40)])   # 涨
        await _seed_symbol(db_session, ETH, [100.0 - i for i in range(40)])   # 跌
        ts = (T0 + 39 * HOUR).isoformat()

        response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC, ETH), "ts": ts,
                # 第一组:涨 且 波动率有值;第二组:跌得够狠。两组各命中一个。
                "expression": "(momentum_7 > 0 and volatility_20 > -1) or momentum_7 < -0.001",
            },
        )
        assert response.status_code == 200
        assert {r["symbol"] for r in response.json()["results"]} == {BTC, ETH}

    async def test_rank_reads_the_cross_sectional_quantile(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0 + 3 * i for i in range(8)])
        await _seed_symbol(db_session, ETH, [100.0 + i for i in range(8)])
        await _seed_symbol(db_session, SOL, [100.0 - i for i in range(8)])
        ts = (T0 + 7 * HOUR).isoformat()

        response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC, ETH, SOL), "ts": ts,
                "expression": "rank(momentum_7) >= 0.67",
            },
        )
        assert response.status_code == 200
        assert {r["symbol"] for r in response.json()["results"]} == {BTC}

    async def test_a_bad_expression_is_a_422_with_a_readable_reason(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(8)])

        response = await client.post(
            "/api/screener",
            json={"members": _members(BTC), "expression": "momentum_7 >"},
        )
        assert response.status_code == 422
        assert "筛选表达式" in response.json()["detail"]

    async def test_an_unknown_factor_in_the_expression_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """与结构化条件同一条规则:引用了不存在的因子要说出来,不能默默
        当成"这个标的算不出来"然后返回空结果。"""
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(8)])

        response = await client.post(
            "/api/screener",
            json={"members": _members(BTC), "expression": "not_a_factor > 0"},
        )
        assert response.status_code == 422
        assert "未知因子" in response.json()["detail"]

    async def test_the_expression_takes_precedence_over_conditions(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """两套并存,给了表达式就完全走表达式那条路——不能两边的结果取交集,
        那会让人以为自己写的表达式没生效。"""
        await _seed_symbol(db_session, BTC, [100.0 + i for i in range(8)])
        ts = (T0 + 7 * HOUR).isoformat()

        response = await client.post(
            "/api/screener",
            json={
                "members": _members(BTC), "ts": ts,
                "expression": "momentum_7 > -99999",
                # 这条如果也生效,结果会是空的。
                "conditions": [{"factor_name": "momentum_7", "op": "gt", "threshold": 99999}],
            },
        )
        assert response.status_code == 200
        assert len(response.json()["results"]) == 1
