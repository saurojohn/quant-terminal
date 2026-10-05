"""行情 REST API(Task 9)。

用真实测试数据库跑(`db_session` fixture),不 mock 仓储层——这层的价值
恰恰在于"参数怎么被翻译成 SQL、边界条件怎么处理",mock 掉仓储就测不到这些。

**用 `httpx.AsyncClient` + `ASGITransport`,不用 `fastapi.testclient.TestClient`。**
`TestClient` 在独立线程的事件循环里跑 ASGI app;`db_session` fixture 建立的
asyncpg 连接绑定在 pytest-asyncio 的事件循环上——两者一混,asyncpg 会抛
"attached to a different loop"。`AsyncClient` 直接在当前事件循环里跑,
天然与 `db_session` 共享同一个循环。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.market import _session
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.domain.market_data import FundingRate, Kline, OpenInterestPoint
from app.main import app
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository

T = datetime(2026, 1, 1, tzinfo=UTC)


def make_instrument(
    symbol: str, exchange: str = "gateio", contract_type: ContractType = ContractType.LINEAR_PERP
) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0,
        exchange=exchange,
        symbol=symbol,
        raw_symbol=f"{base}_USDT",
        contract_type=contract_type,
        base=base,
        quote="USDT",
        settle="USDT",
        tick_size=Decimal("0.1"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        contract_size=Decimal("0.0001"),
        max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT,
        margin_tiers=[],
        funding_interval_hours=8,
        status=InstrumentStatus.TRADING,
        listed_at=T,
        delisted_at=None,
    )


def kline(open_time: datetime, price: str) -> Kline:
    p = Decimal(price)
    return Kline(
        open_time=open_time, open=p, high=p, low=p, close=p,
        volume=Decimal(1), quote_volume=p, trades=1,
    )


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


@pytest.fixture
async def btc_id(db_session: AsyncSession) -> int:
    ids = await InstrumentRepository(db_session).upsert_many(
        [make_instrument("BTC/USDT:USDT", "gateio")]
    )
    await db_session.commit()
    return ids["BTC/USDT:USDT"]


class TestExchanges:
    async def test_lists_distinct_exchanges(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await InstrumentRepository(db_session).upsert_many(
            [make_instrument("BTC/USDT:USDT", "gateio"), make_instrument("BTC/USDT:USDT", "binance")]
        )
        await db_session.commit()

        response = await client.get("/api/exchanges")
        assert response.status_code == 200
        assert response.json() == ["binance", "gateio"]

    async def test_empty_when_no_instruments(self, client: AsyncClient) -> None:
        response = await client.get("/api/exchanges")
        assert response.json() == []


class TestInstruments:
    async def test_lists_all_by_default(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await InstrumentRepository(db_session).upsert_many(
            [make_instrument("BTC/USDT:USDT"), make_instrument("ETH/USDT:USDT")]
        )
        await db_session.commit()

        response = await client.get("/api/instruments")
        assert response.status_code == 200
        symbols = [i["symbol"] for i in response.json()]
        assert symbols == ["BTC/USDT:USDT", "ETH/USDT:USDT"]

    async def test_filters_by_exchange(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await InstrumentRepository(db_session).upsert_many(
            [make_instrument("BTC/USDT:USDT", "gateio"), make_instrument("BTC/USDT:USDT", "binance")]
        )
        await db_session.commit()

        response = await client.get("/api/instruments", params={"exchange": "binance"})
        results = response.json()
        assert len(results) == 1
        assert results[0]["exchange"] == "binance"

    async def test_filters_by_status(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        response = await client.get("/api/instruments", params={"status": "delisted"})
        assert response.status_code == 200
        assert response.json() == []

    async def test_rejects_unknown_status(self, client: AsyncClient) -> None:
        response = await client.get("/api/instruments", params={"status": "not_a_status"})
        assert response.status_code == 422
        assert "not_a_status" in response.json()["detail"]

    async def test_rejects_unknown_contract_type(self, client: AsyncClient) -> None:
        response = await client.get("/api/instruments", params={"contract_type": "bogus"})
        assert response.status_code == 422


class TestKlines:
    async def test_returns_klines_in_ascending_order(
        self, client: AsyncClient, db_session: AsyncSession, btc_id: int
    ) -> None:
        bars = [kline(T + timedelta(hours=i), str(100 + i)) for i in range(5)]
        await MarketDataRepository(db_session).upsert_klines(btc_id, "1h", bars)
        await db_session.commit()

        response = await client.get(
            "/api/klines",
            params={"exchange": "gateio", "symbol": "BTC/USDT:USDT", "interval": "1h"},
        )
        assert response.status_code == 200
        body = response.json()
        assert len(body) == 5
        assert body[0]["open"] == "100.00000000"
        assert body[-1]["open"] == "104.00000000"

    async def test_limit_takes_the_most_recent_bars_not_the_earliest(
        self, client: AsyncClient, db_session: AsyncSession, btc_id: int
    ) -> None:
        """`limit` 必须取**最新**的一端。取错方向会让"拖动加载最近历史"
        变成永远拿到同一段最早的旧数据。
        """
        bars = [kline(T + timedelta(hours=i), str(100 + i)) for i in range(10)]
        await MarketDataRepository(db_session).upsert_klines(btc_id, "1h", bars)
        await db_session.commit()

        response = await client.get(
            "/api/klines",
            params={
                "exchange": "gateio", "symbol": "BTC/USDT:USDT", "interval": "1h", "limit": 3
            },
        )
        body = response.json()
        assert len(body) == 3
        # 最新 3 根:第 7、8、9 小时,且仍按时间升序排列。
        assert [b["open"] for b in body] == ["107.00000000", "108.00000000", "109.00000000"]

    async def test_rejects_invalid_interval(self, client: AsyncClient) -> None:
        response = await client.get(
            "/api/klines",
            params={"exchange": "gateio", "symbol": "BTC/USDT:USDT", "interval": "3m"},
        )
        assert response.status_code == 422
        assert "3m" in response.json()["detail"]

    async def test_rejects_unknown_instrument(self, client: AsyncClient) -> None:
        response = await client.get(
            "/api/klines",
            params={"exchange": "gateio", "symbol": "NOPE/USDT:USDT", "interval": "1h"},
        )
        assert response.status_code == 422
        assert "NOPE/USDT:USDT" in response.json()["detail"]

    async def test_rejects_limit_above_max(self, client: AsyncClient) -> None:
        response = await client.get(
            "/api/klines",
            params={
                "exchange": "gateio", "symbol": "BTC/USDT:USDT", "interval": "1h", "limit": 999999
            },
        )
        assert response.status_code == 422

    async def test_respects_time_range(
        self, client: AsyncClient, db_session: AsyncSession, btc_id: int
    ) -> None:
        bars = [kline(T + timedelta(hours=i), str(100 + i)) for i in range(5)]
        await MarketDataRepository(db_session).upsert_klines(btc_id, "1h", bars)
        await db_session.commit()

        response = await client.get(
            "/api/klines",
            params={
                "exchange": "gateio", "symbol": "BTC/USDT:USDT", "interval": "1h",
                "start": (T + timedelta(hours=2)).isoformat(),
                "end": (T + timedelta(hours=3)).isoformat(),
            },
        )
        body = response.json()
        assert len(body) == 2


class TestFundingRates:
    async def test_returns_rates_in_ascending_order(
        self, client: AsyncClient, db_session: AsyncSession, btc_id: int
    ) -> None:
        rates = [
            FundingRate(funding_time=T + timedelta(hours=8 * i), rate=Decimal("0.0001") * i,
                        mark_price=Decimal(60000))
            for i in range(3)
        ]
        await MarketDataRepository(db_session).upsert_funding_rates(btc_id, rates)
        await db_session.commit()

        response = await client.get(
            "/api/funding-rates", params={"exchange": "gateio", "symbol": "BTC/USDT:USDT"}
        )
        assert response.status_code == 200
        body = response.json()
        assert len(body) == 3
        assert body[0]["rate"] == "0E-10"
        assert body[-1]["rate"] == "0.0002000000"

    async def test_rejects_unknown_instrument(self, client: AsyncClient) -> None:
        response = await client.get(
            "/api/funding-rates", params={"exchange": "gateio", "symbol": "NOPE/USDT:USDT"}
        )
        assert response.status_code == 422


class TestFundingStatus:
    async def test_no_history_yields_null_current_rate(
        self, client: AsyncClient, btc_id: int
    ) -> None:
        response = await client.get(
            "/api/funding-status", params={"exchange": "gateio", "symbol": "BTC/USDT:USDT"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["current_rate"] is None
        assert body["last_funding_time"] is None
        assert body["next_funding_time"] is not None

    async def test_reports_latest_settled_rate(
        self, client: AsyncClient, db_session: AsyncSession, btc_id: int
    ) -> None:
        rates = [
            FundingRate(funding_time=T, rate=Decimal("0.0001"), mark_price=Decimal(60000)),
            FundingRate(
                funding_time=T + timedelta(hours=8), rate=Decimal("0.0002"),
                mark_price=Decimal(61000),
            ),
        ]
        await MarketDataRepository(db_session).upsert_funding_rates(btc_id, rates)
        await db_session.commit()

        response = await client.get(
            "/api/funding-status", params={"exchange": "gateio", "symbol": "BTC/USDT:USDT"}
        )
        body = response.json()
        assert body["current_rate"] == "0.0002000000"

    async def test_next_funding_time_respects_contract_interval(
        self, client: AsyncClient, btc_id: int
    ) -> None:
        """8h 结算的合约,下次结算必须落在 UTC 0/8/16 点上 —— 不能假设固定偏移。"""
        response = await client.get(
            "/api/funding-status", params={"exchange": "gateio", "symbol": "BTC/USDT:USDT"}
        )
        next_time = datetime.fromisoformat(response.json()["next_funding_time"])
        assert next_time.hour in (0, 8, 16)
        assert next_time.minute == 0


class TestFundingStatusBatch:
    """代码审查发现:行情列表页曾经对每个展示中的合约都单独发一次
    `/funding-status` 请求(`MarketList.tsx` 的 `useQueries` 按合约数量
    展开)。这个批量端点一次请求覆盖任意多个合约,断言结果与逐个调用
    `/funding-status` 完全一致——批量不能改变语义,只能省请求数。
    """

    async def test_matches_individual_calls_for_multiple_symbols(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        ids = await InstrumentRepository(db_session).upsert_many(
            [make_instrument("BTC/USDT:USDT"), make_instrument("ETH/USDT:USDT")]
        )
        await db_session.commit()
        rates = [FundingRate(funding_time=T, rate=Decimal("0.0001"), mark_price=Decimal(60000))]
        await MarketDataRepository(db_session).upsert_funding_rates(ids["BTC/USDT:USDT"], rates)
        await db_session.commit()

        response = await client.post(
            "/api/funding-status/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": "BTC/USDT:USDT"},
                    {"exchange": "gateio", "symbol": "ETH/USDT:USDT"},
                ]
            },
        )
        assert response.status_code == 200, response.text
        by_symbol = {item["symbol"]: item for item in response.json()}
        assert set(by_symbol) == {"BTC/USDT:USDT", "ETH/USDT:USDT"}
        assert by_symbol["BTC/USDT:USDT"]["current_rate"] == "0.0001000000"
        assert by_symbol["ETH/USDT:USDT"]["current_rate"] is None

    async def test_unknown_symbol_is_silently_absent_not_an_error(
        self, client: AsyncClient, btc_id: int
    ) -> None:
        """批量端点的语义是"尽量给出已知的",不是"任何一个查不到就整批
        失败"——单点端点对未知合约返回 422,批量端点不能照搬这个行为,
        否则一个前端还没来得及从列表里移除的下架合约会让整批请求全失败。
        """
        response = await client.post(
            "/api/funding-status/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": "BTC/USDT:USDT"},
                    {"exchange": "gateio", "symbol": "NOPE/USDT:USDT"},
                ]
            },
        )
        assert response.status_code == 200
        symbols = {item["symbol"] for item in response.json()}
        assert symbols == {"BTC/USDT:USDT"}

    async def test_empty_instruments_list_is_rejected(self, client: AsyncClient) -> None:
        response = await client.post("/api/funding-status/batch", json={"instruments": []})
        assert response.status_code == 422


class TestOpenInterest:
    async def test_returns_null_when_no_data(self, client: AsyncClient, btc_id: int) -> None:
        """**不是所有合约都持续采集 OI**(Task 8 只订阅白名单)。缺数据时
        必须能区分"合约不存在"(422)与"合约存在但没有 OI"(200 + null)。
        """
        response = await client.get(
            "/api/open-interest", params={"exchange": "gateio", "symbol": "BTC/USDT:USDT"}
        )
        assert response.status_code == 200
        assert response.json() is None

    async def test_returns_latest_point(
        self, client: AsyncClient, db_session: AsyncSession, btc_id: int
    ) -> None:
        points = [
            OpenInterestPoint(ts=T, oi=Decimal(1000), oi_value=Decimal(60_000_000)),
            OpenInterestPoint(
                ts=T + timedelta(hours=1), oi=Decimal(1100), oi_value=Decimal(66_000_000)
            ),
        ]
        await MarketDataRepository(db_session).upsert_open_interest(btc_id, points)
        await db_session.commit()

        response = await client.get(
            "/api/open-interest", params={"exchange": "gateio", "symbol": "BTC/USDT:USDT"}
        )
        body = response.json()
        assert body["oi"] == "1100.00000000"

    async def test_rejects_unknown_instrument(self, client: AsyncClient) -> None:
        response = await client.get(
            "/api/open-interest", params={"exchange": "gateio", "symbol": "NOPE/USDT:USDT"}
        )
        assert response.status_code == 422


class TestOpenInterestBatch:
    async def test_symbols_without_data_are_absent_not_null(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """单点端点对没有 OI 数据的合约返回 `200 + null`(不是所有合约都
        持续采集,Task 8 只订阅白名单)。批量端点表达同一件事的方式不同:
        直接把这一项从列表里剔除,而不是塞一个全 null 的对象进去——
        `OpenInterestStatusOut` 的字段是 non-optional 的,"没有数据"只能
        用"这一项不存在"表达。
        """
        ids = await InstrumentRepository(db_session).upsert_many(
            [make_instrument("BTC/USDT:USDT"), make_instrument("ETH/USDT:USDT")]
        )
        await db_session.commit()
        points = [OpenInterestPoint(ts=T, oi=Decimal(1000), oi_value=Decimal(60_000_000))]
        await MarketDataRepository(db_session).upsert_open_interest(ids["BTC/USDT:USDT"], points)
        await db_session.commit()

        response = await client.post(
            "/api/open-interest/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": "BTC/USDT:USDT"},
                    {"exchange": "gateio", "symbol": "ETH/USDT:USDT"},
                ]
            },
        )
        assert response.status_code == 200, response.text
        by_symbol = {item["symbol"]: item for item in response.json()}
        assert set(by_symbol) == {"BTC/USDT:USDT"}
        assert by_symbol["BTC/USDT:USDT"]["oi"] == "1000.00000000"


class TestOpenInterestHistory:
    async def test_returns_series_in_ascending_order(
        self, client: AsyncClient, db_session: AsyncSession, btc_id: int
    ) -> None:
        points = [
            OpenInterestPoint(ts=T, oi=Decimal(1000), oi_value=Decimal(60_000_000)),
            OpenInterestPoint(
                ts=T + timedelta(hours=1), oi=Decimal(1100), oi_value=Decimal(66_000_000)
            ),
            OpenInterestPoint(
                ts=T + timedelta(hours=2), oi=Decimal(900), oi_value=Decimal(54_000_000)
            ),
        ]
        await MarketDataRepository(db_session).upsert_open_interest(btc_id, points)
        await db_session.commit()

        response = await client.get(
            "/api/open-interest-history", params={"exchange": "gateio", "symbol": "BTC/USDT:USDT"}
        )
        assert response.status_code == 200
        body = response.json()
        assert [p["oi"] for p in body] == ["1000.00000000", "1100.00000000", "900.00000000"]

    async def test_empty_when_no_data(self, client: AsyncClient, btc_id: int) -> None:
        """与单点接口不同,列表接口在无数据时返回空数组而不是 null——
        调用方(图表)按数组遍历,空数组本就是"没有可画的点"的自然表达。"""
        response = await client.get(
            "/api/open-interest-history", params={"exchange": "gateio", "symbol": "BTC/USDT:USDT"}
        )
        assert response.status_code == 200
        assert response.json() == []

    async def test_limit_takes_the_most_recent_points(
        self, client: AsyncClient, db_session: AsyncSession, btc_id: int
    ) -> None:
        points = [
            OpenInterestPoint(ts=T + timedelta(hours=i), oi=Decimal(i), oi_value=Decimal(i))
            for i in range(5)
        ]
        await MarketDataRepository(db_session).upsert_open_interest(btc_id, points)
        await db_session.commit()

        response = await client.get(
            "/api/open-interest-history",
            params={"exchange": "gateio", "symbol": "BTC/USDT:USDT", "limit": 2},
        )
        body = response.json()
        assert [p["oi"] for p in body] == ["3.00000000", "4.00000000"]

    async def test_rejects_unknown_instrument(self, client: AsyncClient) -> None:
        response = await client.get(
            "/api/open-interest-history", params={"exchange": "gateio", "symbol": "NOPE/USDT:USDT"}
        )
        assert response.status_code == 422


class TestKlinesBatch:
    """`POST /api/klines/batch`。

    行情列表页要给当前展示的每个合约各取最近若干根算 24h 涨跌,此前是
    `useQueries` 按合约数量扇出——21 个合约就是 21 次往返,还要排浏览器
    每源 6 条连接的队。实测按 6 并发模拟:逐个 561–719ms,一次批量
    96–109ms。资金费与持仓量早就改成批量了,这一路是被落下的。

    **批量不能改变语义,只能省请求数**——所以这里逐条对着 `/klines` 比。
    """

    async def test_it_matches_the_single_endpoint_exactly(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        ids = await InstrumentRepository(db_session).upsert_many(
            [make_instrument("BTC/USDT:USDT"), make_instrument("ETH/USDT:USDT")]
        )
        await db_session.commit()
        repo = MarketDataRepository(db_session)
        for symbol, base in [("BTC/USDT:USDT", 60000), ("ETH/USDT:USDT", 3000)]:
            await repo.upsert_klines(
                ids[symbol], "1h",
                [
                    Kline(
                        open_time=T + timedelta(hours=i),
                        open=Decimal(base + i), high=Decimal(base + i),
                        low=Decimal(base + i), close=Decimal(base + i),
                        volume=Decimal(1), quote_volume=Decimal(10), trades=1,
                    )
                    for i in range(40)
                ],
            )
        await db_session.commit()

        batch = await client.post(
            "/api/klines/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": "BTC/USDT:USDT"},
                    {"exchange": "gateio", "symbol": "ETH/USDT:USDT"},
                ],
                "interval": "1h",
                "limit": 25,
            },
        )
        assert batch.status_code == 200, batch.text
        by_symbol = {item["symbol"]: item["klines"] for item in batch.json()}
        assert set(by_symbol) == {"BTC/USDT:USDT", "ETH/USDT:USDT"}

        for symbol, batched in by_symbol.items():
            single = await client.get(
                "/api/klines",
                params={"exchange": "gateio", "symbol": symbol, "interval": "1h", "limit": 25},
            )
            assert single.status_code == 200
            assert batched == single.json(), f"{symbol} 批量与单点结果不一致"

    async def test_it_returns_the_newest_bars_in_ascending_order(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """**取最新的 N 根,再按时间升序返回**——与 `load_klines` 同一个约定。
        LATERAL 内部是倒序取的,漏掉那次 reverse 就会整段反过来,而图表拿到
        反序数据画出来的是一条镜像的曲线,不会报错。"""
        ids = await InstrumentRepository(db_session).upsert_many(
            [make_instrument("BTC/USDT:USDT")]
        )
        await db_session.commit()
        await MarketDataRepository(db_session).upsert_klines(
            ids["BTC/USDT:USDT"], "1h",
            [
                Kline(
                    open_time=T + timedelta(hours=i),
                    open=Decimal(i), high=Decimal(i), low=Decimal(i), close=Decimal(i),
                    volume=Decimal(1), quote_volume=Decimal(1), trades=1,
                )
                for i in range(40)
            ],
        )
        await db_session.commit()

        response = await client.post(
            "/api/klines/batch",
            json={
                "instruments": [{"exchange": "gateio", "symbol": "BTC/USDT:USDT"}],
                "interval": "1h",
                "limit": 5,
            },
        )
        closes = [k["close"] for k in response.json()[0]["klines"]]
        # 40 根里最新的 5 根是 35..39,升序。
        assert closes == ["35.00000000", "36.00000000", "37.00000000", "38.00000000", "39.00000000"]

    async def test_an_unknown_symbol_is_silently_absent(
        self, client: AsyncClient, btc_id: int
    ) -> None:
        """与 `/funding-status/batch` 同一条语义:一个前端还没来得及移除的
        下架合约不能让整批失败。"""
        response = await client.post(
            "/api/klines/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": "BTC/USDT:USDT"},
                    {"exchange": "gateio", "symbol": "NOPE/USDT:USDT"},
                ],
                "interval": "1h",
                "limit": 5,
            },
        )
        assert response.status_code == 200
        assert all(item["symbol"] != "NOPE/USDT:USDT" for item in response.json())

    async def test_a_symbol_with_no_data_is_absent_rather_than_an_empty_list(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        ids = await InstrumentRepository(db_session).upsert_many(
            [make_instrument("BTC/USDT:USDT"), make_instrument("ETH/USDT:USDT")]
        )
        await db_session.commit()
        await MarketDataRepository(db_session).upsert_klines(
            ids["BTC/USDT:USDT"], "1h",
            [Kline(open_time=T, open=Decimal(1), high=Decimal(1), low=Decimal(1),
                   close=Decimal(1), volume=Decimal(1), quote_volume=Decimal(1), trades=1)],
        )
        await db_session.commit()

        response = await client.post(
            "/api/klines/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": "BTC/USDT:USDT"},
                    {"exchange": "gateio", "symbol": "ETH/USDT:USDT"},
                ],
                "interval": "1h", "limit": 5,
            },
        )
        assert [item["symbol"] for item in response.json()] == ["BTC/USDT:USDT"]

    async def test_a_bad_interval_is_422(self, client: AsyncClient, btc_id: int) -> None:
        response = await client.post(
            "/api/klines/batch",
            json={
                "instruments": [{"exchange": "gateio", "symbol": "BTC/USDT:USDT"}],
                "interval": "3h", "limit": 5,
            },
        )
        assert response.status_code == 422


class TestKlinesBatchLimits:
    """批量端点的总量上限。

    **合约数与 limit 各自的上限挡不住它们的乘积。** `instruments` 的
    `max_length=2000` 是按"每个合约回一行"(资金费/持仓量)定的,而这里每个
    合约回 `limit` 行——两者相乘是 200 万行。端点未鉴权,一个 POST 就能让
    后端物化两百万个 `Kline`、序列化成几百 MB,再由 `GZipMiddleware` 在事件
    循环上整段压缩,期间整个 API 进程不响应任何请求。

    单合约的 `GET /klines` 一直有 `MAX_KLINE_LIMIT` 的硬顶,批量端点加上来
    的时候漏了对应的那条。
    """

    async def test_a_huge_product_is_rejected(self, client: AsyncClient, btc_id: int) -> None:
        response = await client.post(
            "/api/klines/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": f"SYM{i}/USDT:USDT"} for i in range(2000)
                ],
                "interval": "1h",
                "limit": 1000,
            },
        )
        assert response.status_code == 422
        assert "超过单次批量上限" in response.text

    async def test_the_real_market_list_usage_is_unaffected(
        self, client: AsyncClient, btc_id: int
    ) -> None:
        """**上限是按真实用法定的,不是拍的。** 行情页是 N 个合约 × 25 根
        (`KLINE_LOOKBACK`),2000 × 25 = 50000 正好等于上限,一格都不受影响。"""
        response = await client.post(
            "/api/klines/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": f"SYM{i}/USDT:USDT"} for i in range(2000)
                ],
                "interval": "1h",
                "limit": 25,
            },
        )
        assert response.status_code == 200

    async def test_duplicate_symbols_collapse_to_one_entry(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """请求里写了两遍同一个合约,结果里只出现一次。

        注:这一条走不到 LATERAL 的去重——`resolve_ids` 返回的是以
        `(exchange, symbol)` 为键的字典,重复项在到达仓储层之前就已经合并了。
        仓储层自己的去重由
        `test_market_data_repository.py::TestBatchLoadersMatchTheSingleOnes`
        那条覆盖(**这一点是在还原去重逻辑、发现这条测试照样通过时才弄清的**)。
        """
        ids = await InstrumentRepository(db_session).upsert_many([make_instrument("BTC/USDT:USDT")])
        await db_session.commit()
        await MarketDataRepository(db_session).upsert_klines(
            ids["BTC/USDT:USDT"], "1h",
            [
                Kline(open_time=T + timedelta(hours=i), open=Decimal(i), high=Decimal(i),
                      low=Decimal(i), close=Decimal(i), volume=Decimal(1),
                      quote_volume=Decimal(1), trades=1)
                for i in range(5)
            ],
        )
        await db_session.commit()

        response = await client.post(
            "/api/klines/batch",
            json={
                "instruments": [
                    {"exchange": "gateio", "symbol": "BTC/USDT:USDT"},
                    {"exchange": "gateio", "symbol": "BTC/USDT:USDT"},
                ],
                "interval": "1h", "limit": 5,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert len(body) == 1, "同一个合约不该出现两次"
        assert len(body[0]["klines"]) == 5, "序列被追加了两遍"
