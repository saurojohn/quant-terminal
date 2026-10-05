"""回测任务 API(Task 21)。

**HTTP 层**(`TestListStrategies`/`TestCreateBacktest*`/`TestGetAndListBacktests`)
只验证提交/查询/校验——不在这层跑真实回测,那是 arq worker 的职责,进程外
异步执行,单元测试里没有一个真的在跑的 worker。

**worker 层**(`TestWorkerExecute*`/`TestDeterminism`)直接调用
`app.worker._execute(session, run)`,用 `db_session` 这个事务性测试库
fixture,不经过 `run_backtest()` 那层——`run_backtest` 自己会用
`get_sessionmaker()` 开全新连接,那绑定的是**真实开发库**而不是测试库
(`conftest.py` 的隔离机制只作用于同一个 fixture 提供的连接),在 pytest
进程里直接跑 `run_backtest()` 会写脏开发库。`_execute` 接受注入的
`session`,天然可测;`run_backtest` 那层薄薄的状态机包装留给真实环境的
手工验证(与 arq worker + Redis 一起跑)。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.backtests import _session
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument, MarginTier
from app.domain.market_data import Kline
from app.main import app
from app.models.strategy import BacktestRun, BacktestStatus
from app.repositories.backtest import BacktestRunRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.strategy import StrategyRepository, seed_builtin_strategies
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from app.services.sweep_grid import WINDOW_AXIS
from app.worker import BacktestDataError, _execute

#: 用于"这个资源不属于我"类测试的哨兵 id。真正的默认用户 id 由
#: `seed_default_user` 现查(见 `_make_run` 的说明),不能假设是任何固定值;
#: 这个哨兵只需要保证在单次测试运行中不会撞上真实 id 即可。
STRANGER_USER_ID = 999_999_999

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def make_instrument(symbol: str = BTC, exchange: str = "gateio") -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0,
        exchange=exchange,
        symbol=symbol,
        raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP,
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
        listed_at=T0 - 365 * HOUR * 24,
        delisted_at=None,
    )


def make_tiers() -> list[MarginTier]:
    return [
        MarginTier(
            notional_floor=Decimal(0),
            notional_cap=Decimal(50_000_000),
            maintenance_margin_rate=Decimal("0.005"),
            maintenance_amount=Decimal(0),
            max_leverage=100,
        )
    ]


def make_bars(n: int, start_price: float = 100.0, drift: float = 0.001) -> list[Kline]:
    price = start_price
    bars = []
    for i in range(n):
        price *= 1 + drift
        p = Decimal(str(round(price, 4)))
        bars.append(
            Kline(
                open_time=T0 + i * HOUR, open=p, high=p * Decimal("1.01"),
                low=p * Decimal("0.99"), close=p, volume=Decimal(1),
                quote_volume=p, trades=1,
            )
        )
    return bars


async def _seed_symbol(session: AsyncSession, symbol: str = BTC, n_bars: int = 100) -> int:
    """插入一个可回测的合约:合约元数据 + 档位 + K 线。返回 instrument_id。"""
    ids = await InstrumentRepository(session).upsert_many([make_instrument(symbol)])
    instrument_id = ids[symbol]
    await InstrumentRepository(session).upsert_margin_tiers(instrument_id, make_tiers())
    await MarketDataRepository(session).upsert_klines(instrument_id, "1h", make_bars(n_bars))
    return instrument_id


async def _make_run(
    session: AsyncSession,
    *,
    instrument_ids: list[int],
    strategy_key: str = "momentum_rotation",
    strategy_params: dict | None = None,
    start: datetime = T0,
    end: datetime | None = None,
    fee_config: dict | None = None,
    leverage: int = 1,
):
    """**不要硬编码 `user_id = 1`。** Postgres 序列不随事务回滚——
    `db_session` fixture 让每个测试的写入在结束时回滚,但序列已经被消耗掉的
    值不会退回去。跑完整个测试套件后,"默认用户的 id 恒为 1"这个假设在
    单个测试里成立,合到一起跑就不成立了。真实的 id 只能现查。
    """
    user = await seed_default_user(session)
    strategy_ids = await seed_builtin_strategies(session, user.id)
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc(
        instrument_ids, start
    )
    run = await BacktestRunRepository(session, user.id).create_run(
        strategy_id=strategy_ids[strategy_key],
        universe_id=universe.id,
        params={
            "interval": "1h",
            "leverage": leverage,
            "strategy_params": strategy_params or {},
        },
        start=start,
        end=end or (start + 90 * HOUR),
        initial_capital=Decimal(100_000),
        # 注意:不能写成 `fee_config or {...}` —— 调用方显式传 `{}`(用来测试
        # "空 fee_config 必须被拒绝")时,空字典是 falsy,`or` 会悄悄换成默认值,
        # 这条用例就测不到任何东西。只有真正没传(`None`)才补默认值。
        fee_config=(
            {"maker_fee": "-0.0001", "taker_fee": "0.00075"}
            if fee_config is None
            else fee_config
        ),
        slippage_config={"bps": "0"},
    )
    return run


@pytest.fixture(autouse=True)
async def _reset_arq_pool():
    """`get_arq_pool()` 的连接池单例绑定在**第一次调用它的那个事件循环**上。
    `pytest-asyncio` 给每个测试函数一个新循环,不清空的话,后一个测试会
    复用前一个测试那个循环上的连接,读响应时循环已经关闭
    ——与 `test_market_ws.py` 的 `get_redis.cache_clear()` 是同一个坑。
    """
    import app.queue as queue_module

    queue_module._pool = None
    yield
    if queue_module._pool is not None:
        await queue_module._pool.aclose()
        queue_module._pool = None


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


def _valid_body(**overrides: object) -> dict:
    body = {
        "strategy_key": "momentum_rotation",
        "strategy_params": {},
        "exchange": "gateio",
        "symbols": [BTC],
        "interval": "1h",
        "start": T0.isoformat(),
        "end": (T0 + 90 * HOUR).isoformat(),
        "initial_capital": "100000",
        "leverage": 1,
        "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075"},
    }
    body.update(overrides)
    return body


class TestListStrategies:
    async def test_lists_the_built_ins(self, client: AsyncClient) -> None:
        response = await client.get("/api/strategies")
        assert response.status_code == 200
        keys = {s["key"] for s in response.json()}
        assert keys == {
            "momentum_rotation", "volatility_adjusted_momentum", "funding_carry",
            "mean_reversion", "low_volatility", "breakout_momentum",
            "trend_filtered_momentum",
        }

    async def test_each_entry_has_a_params_schema(self, client: AsyncClient) -> None:
        response = await client.get("/api/strategies")
        for entry in response.json():
            assert entry["params_schema"], entry["key"]
            assert "top_n" in entry["params_schema"]


class TestCreateBacktestValidation:
    """校验失败必须在提交阶段(422)拦下,不能排进队列才发现。"""

    async def test_unknown_strategy_key_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        response = await client.post(
            "/api/backtests", json=_valid_body(strategy_key="does_not_exist")
        )
        assert response.status_code == 422

    async def test_invalid_strategy_params_are_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        response = await client.post(
            "/api/backtests", json=_valid_body(strategy_params={"top_n": -1})
        )
        assert response.status_code == 422

    async def test_unknown_symbol_is_rejected(self, client: AsyncClient) -> None:
        response = await client.post(
            "/api/backtests", json=_valid_body(symbols=["DOES_NOT/EXIST:USDT"])
        )
        assert response.status_code == 422
        assert "DOES_NOT" in response.json()["detail"]

    async def test_end_before_start_is_rejected(self, client: AsyncClient) -> None:
        response = await client.post(
            "/api/backtests",
            json=_valid_body(start=T0.isoformat(), end=(T0 - HOUR).isoformat()),
        )
        assert response.status_code == 422

    async def test_missing_fee_config_is_rejected(self, client: AsyncClient) -> None:
        body = _valid_body()
        del body["fee_config"]
        response = await client.post("/api/backtests", json=body)
        assert response.status_code == 422

    async def test_non_positive_initial_capital_is_rejected(self, client: AsyncClient) -> None:
        response = await client.post("/api/backtests", json=_valid_body(initial_capital="0"))
        assert response.status_code == 422

    async def test_oversized_symbols_list_is_rejected(self, client: AsyncClient) -> None:
        """代码审查发现:`symbols` 之前没有上限,超长列表会让回测按每个
        symbol 都真的去拉一遍历史数据——`max_length=2000` 在提交阶段(422)
        就拦下,不会排进队列才发现。"""
        response = await client.post(
            "/api/backtests",
            json=_valid_body(symbols=[f"SYM{i}/USDT:USDT" for i in range(2001)]),
        )
        assert response.status_code == 422


class TestCreateBacktestHappyPath:
    async def test_submission_returns_immediately_as_pending(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        response = await client.post("/api/backtests", json=_valid_body())
        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "pending"
        assert body["progress_pct"] == 0
        assert isinstance(body["id"], int)


class TestGetAndListBacktests:
    async def test_get_unknown_id_is_404(self, client: AsyncClient) -> None:
        response = await client.get("/api/backtests/999999")
        assert response.status_code == 404

    async def test_get_returns_what_was_submitted(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        created = (await client.post("/api/backtests", json=_valid_body())).json()
        response = await client.get(f"/api/backtests/{created['id']}")
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == created["id"]
        assert body["result"] is None, "还没有 worker 跑过,结果应当是 None"
        assert body["params"]["strategy_params"] == {}

    async def test_list_includes_submitted_runs(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        created = (await client.post("/api/backtests", json=_valid_body())).json()
        response = await client.get("/api/backtests")
        assert response.status_code == 200
        assert created["id"] in [r["id"] for r in response.json()]


class TestWorkerExecute:
    async def test_produces_a_complete_result_payload(self, db_session: AsyncSession) -> None:
        instrument_id = await _seed_symbol(db_session, n_bars=100)
        run = await _make_run(db_session, instrument_ids=[instrument_id])

        payload = await _execute(db_session, run)

        assert set(payload) == {
            "metrics_json", "equity_curve", "fills_json", "rebalances_json",
            "degradation_notes",
        }
        assert payload["equity_curve"]["points"], "应当产生权益曲线"
        assert "attribution" in payload["metrics_json"]
        assert payload["metrics_json"]["attribution"]["residual"] is not None

    async def test_leverage_config_is_honored_not_the_exchange_maximum(
        self, db_session: AsyncSession
    ) -> None:
        """Task 20 finding #3 的闭环:请求里的 leverage 必须真正传导到持仓上,
        而不是像最初那样默认吃满 `spec.max_leverage`(这里是 100)。
        """
        instrument_id = await _seed_symbol(db_session, n_bars=100)
        run = await _make_run(db_session, instrument_ids=[instrument_id], leverage=7)

        payload = await _execute(db_session, run)

        leverages = {
            entry["symbol"]: entry["leverage"]
            for entry in payload["metrics_json"]["leverage_series"]
        }
        assert leverages, "这个场景下动量策略应当至少开过一次仓"
        assert set(leverages.values()) == {7}

    async def test_rebalance_details_carry_a_timestamp(self, db_session: AsyncSession) -> None:
        instrument_id = await _seed_symbol(db_session, n_bars=100)
        run = await _make_run(db_session, instrument_ids=[instrument_id])

        payload = await _execute(db_session, run)

        assert payload["rebalances_json"], "应当至少调仓一次"
        first = payload["rebalances_json"][0]
        assert "ts" in first and "target_weights" in first and "deviation" in first


class TestWorkerExecuteFailureModes:
    async def test_empty_universe_raises_a_readable_error(self, db_session: AsyncSession) -> None:
        run = await _make_run(db_session, instrument_ids=[])
        with pytest.raises(BacktestDataError, match="标的池"):
            await _execute(db_session, run)

    async def test_missing_fee_config_keys_raise_even_when_called_directly(
        self, db_session: AsyncSession
    ) -> None:
        """API 层已经校验过 `fee_config` 必填,但 `_execute` 自己也不能失守——
        它是可以被绕开 API 直接调用的(比如未来的批量回测任务),必须独立
        地拒绝不完整的配置,而不是依赖上游一定做过校验。
        """
        instrument_id = await _seed_symbol(db_session)
        run = await _make_run(db_session, instrument_ids=[instrument_id], fee_config={})
        with pytest.raises(BacktestDataError, match="fee_config"):
            await _execute(db_session, run)

    async def test_no_klines_in_the_requested_window_raises(
        self, db_session: AsyncSession
    ) -> None:
        instrument_id = await _seed_symbol(db_session, n_bars=10)
        # 起止区间完全落在有数据的窗口之外
        run = await _make_run(
            db_session,
            instrument_ids=[instrument_id],
            start=T0 + 1000 * HOUR,
            end=T0 + 1010 * HOUR,
        )
        with pytest.raises(BacktestDataError, match="K 线"):
            await _execute(db_session, run)

    async def test_one_failing_run_does_not_corrupt_a_sibling_run_on_the_same_session(
        self, db_session: AsyncSession
    ) -> None:
        """"失败任务不影响其它任务"这条验收要求,在 `_execute` 这一层的
        体现:同一个 session 上,先跑一个必然失败的 run,再跑一个正常的,
        后者必须不受前者影响,干净地成功。
        """
        instrument_id = await _seed_symbol(db_session, n_bars=100)
        broken = await _make_run(db_session, instrument_ids=[])
        healthy = await _make_run(db_session, instrument_ids=[instrument_id])

        with pytest.raises(BacktestDataError):
            await _execute(db_session, broken)

        payload = await _execute(db_session, healthy)
        assert payload["equity_curve"]["points"]


class TestDeterminism:
    """**验收要求:相同参数重复运行结果完全一致。**"""

    async def test_identical_config_produces_identical_serialized_results(
        self, db_session: AsyncSession
    ) -> None:
        import json

        instrument_id = await _seed_symbol(db_session, n_bars=150)
        run_a = await _make_run(db_session, instrument_ids=[instrument_id])
        run_b = await _make_run(db_session, instrument_ids=[instrument_id])

        payload_a = await _execute(db_session, run_a)
        payload_b = await _execute(db_session, run_b)

        assert json.dumps(payload_a, sort_keys=True) == json.dumps(payload_b, sort_keys=True)


class TestBacktestRunRepository:
    async def test_status_transitions_and_error_text_round_trip(
        self, db_session: AsyncSession
    ) -> None:
        instrument_id = await _seed_symbol(db_session)
        run = await _make_run(db_session, instrument_ids=[instrument_id])
        repo = BacktestRunRepository(db_session, run.user_id)

        assert (await repo.get_by_id(run.id)).status == BacktestStatus.PENDING

        await repo.mark_running(run.id)
        assert (await repo.get_by_id(run.id)).status == BacktestStatus.RUNNING

        long_error = "Traceback:\n" + "  x" * 500
        finished = datetime(2026, 1, 5, tzinfo=UTC)
        await repo.mark_failed(run.id, error=long_error, finished_at=finished)
        reloaded = await repo.get_by_id(run.id)
        assert reloaded.status == BacktestStatus.FAILED
        assert reloaded.error == long_error, "完整错误信息必须原样保留,不能被截断"
        assert reloaded.finished_at == finished

    async def test_progress_is_clamped_to_0_100(self, db_session: AsyncSession) -> None:
        instrument_id = await _seed_symbol(db_session)
        run = await _make_run(db_session, instrument_ids=[instrument_id])
        repo = BacktestRunRepository(db_session, run.user_id)

        await repo.set_progress(run.id, 150)
        assert (await repo.get_by_id(run.id)).progress_pct == 100

        await repo.set_progress(run.id, -5)
        assert (await repo.get_by_id(run.id)).progress_pct == 0

    async def test_save_result_is_upsert_not_insert_only(self, db_session: AsyncSession) -> None:
        instrument_id = await _seed_symbol(db_session)
        run = await _make_run(db_session, instrument_ids=[instrument_id])
        repo = BacktestRunRepository(db_session, run.user_id)

        await repo.save_result(
            run.id, metrics_json={"v": 1}, equity_curve={}, fills_json=[],
            rebalances_json=[], degradation_notes={},
        )
        await repo.save_result(
            run.id, metrics_json={"v": 2}, equity_curve={}, fills_json=[],
            rebalances_json=[], degradation_notes={},
        )
        result = await repo.get_result(run.id)
        assert result.metrics_json == {"v": 2}, "第二次调用应当覆盖,而不是报主键冲突"

    async def test_get_result_is_scoped_to_the_owning_user(self, db_session: AsyncSession) -> None:
        """不能靠裸 `run_id` 直查结果表——必须先确认这个 run 属于当前用户。"""
        instrument_id = await _seed_symbol(db_session)
        run = await _make_run(db_session, instrument_ids=[instrument_id])

        other_user_repo = BacktestRunRepository(db_session, user_id=STRANGER_USER_ID)
        assert await other_user_repo.get_result(run.id) is None


class TestStrategyRepository:
    async def test_get_or_create_builtin_is_idempotent(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        repo = StrategyRepository(db_session, user.id)
        first = await repo.get_or_create_builtin(
            code_ref="momentum_rotation", display_name="动量轮动", params_schema={}
        )
        second = await repo.get_or_create_builtin(
            code_ref="momentum_rotation", display_name="动量轮动(改名不影响幂等)",
            params_schema={},
        )
        assert first.id == second.id


class TestUniverseRepository:
    async def test_get_or_create_adhoc_is_idempotent_for_the_same_symbol_set(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        repo = UniverseRepository(db_session, user.id)
        a = await repo.get_or_create_adhoc([3, 1, 2], T0)
        b = await repo.get_or_create_adhoc([1, 2, 3], T0)  # 顺序不同,集合相同
        assert a.id == b.id

    async def test_get_symbols_at_resolves_the_latest_snapshot_not_after_ts(
        self, db_session: AsyncSession
    ) -> None:
        """AD-8:取 `ts` 时刻**已知**的最新快照,不能看见 `ts` 之后才生效的那份。"""
        from app.models.universe import UniverseSnapshot

        user = await seed_default_user(db_session)
        repo = UniverseRepository(db_session, user.id)
        universe = await repo.get_or_create_adhoc([1, 2], T0)
        # 手动插入第二份、更晚生效的快照,模拟标的池成分后来发生了变化。
        db_session.add(
            UniverseSnapshot(
                universe_id=universe.id, effective_from=T0 + 10 * HOUR,
                instrument_ids=[1, 2, 3],
            )
        )
        await db_session.flush()

        assert await repo.get_symbols_at(universe.id, T0 + 5 * HOUR) == [1, 2]
        assert await repo.get_symbols_at(universe.id, T0 + 20 * HOUR) == [1, 2, 3]

    async def test_get_symbols_at_returns_empty_for_a_foreign_universe(
        self, db_session: AsyncSession
    ) -> None:
        owner = await seed_default_user(db_session)
        owner_repo = UniverseRepository(db_session, owner.id)
        universe = await owner_repo.get_or_create_adhoc([1, 2], T0)

        stranger_repo = UniverseRepository(db_session, STRANGER_USER_ID)
        assert await stranger_repo.get_symbols_at(universe.id, T0) == []


class TestCreateSweep:
    """参数扫描(功能 #5)的提交阶段。

    这一层只验证"展开成了几个 run、参数对不对、坏输入有没有被挡下"——
    真正跑回测仍然是 worker 的事,和 `TestCreateBacktest*` 同一个分工。
    """

    def _sweep_body(self, **overrides: object) -> dict:
        body = _valid_body(name="扫描 top_n × lookback", grid={"top_n": [1, 2]})
        body.update(overrides)
        return body

    async def test_expands_into_one_run_per_grid_point(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        response = await client.post(
            "/api/backtest-sweeps",
            json=self._sweep_body(grid={"top_n": [1, 2], "lookback": [10, 20]}),
        )
        assert response.status_code == 201, response.text
        assert response.json()["total_points"] == 4

        detail = await client.get(f"/api/backtest-sweeps/{response.json()['id']}")
        points = detail.json()["points"]
        assert len(points) == 4
        assert [p["params"] for p in points] == [
            {"lookback": 10, "top_n": 1},
            {"lookback": 10, "top_n": 2},
            {"lookback": 20, "top_n": 1},
            {"lookback": 20, "top_n": 2},
        ]

    async def test_fixed_params_are_merged_but_not_echoed_as_swept(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """没被扫的参数每一格都一样,重复列出来只会把表撑宽——但它必须
        真的传给了策略,所以要去子 run 的完整参数里确认。"""
        await _seed_symbol(db_session)
        await db_session.commit()

        created = (
            await client.post(
                "/api/backtest-sweeps",
                json=self._sweep_body(
                    strategy_params={"lookback": 30}, grid={"top_n": [1, 2]}
                ),
            )
        ).json()

        detail = (await client.get(f"/api/backtest-sweeps/{created['id']}")).json()
        assert detail["points"][0]["params"] == {"top_n": 1}, "只回被扫的键"

        run = (
            await client.get(f"/api/backtests/{detail['points'][0]['run_id']}")
        ).json()
        assert run["params"]["strategy_params"] == {"lookback": 30, "top_n": 1}

    async def test_grid_value_overrides_the_fixed_value_of_the_same_param(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        created = (
            await client.post(
                "/api/backtest-sweeps",
                json=self._sweep_body(strategy_params={"top_n": 99}, grid={"top_n": [1]}),
            )
        ).json()
        detail = (await client.get(f"/api/backtest-sweeps/{created['id']}")).json()
        run = (await client.get(f"/api/backtests/{detail['points'][0]['run_id']}")).json()
        assert run["params"]["strategy_params"]["top_n"] == 1

    async def test_one_invalid_grid_point_rejects_the_whole_batch(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """**要么整批成立,要么一个都不建。** 第二个点非法却已经把第一个
        点排进队列的话,要么留一半垃圾数据,要么去撤已经在跑的任务。"""
        await _seed_symbol(db_session)
        await db_session.commit()

        response = await client.post(
            "/api/backtest-sweeps", json=self._sweep_body(grid={"top_n": [1, -5]})
        )
        assert response.status_code == 422

        assert (await client.get("/api/backtest-sweeps")).json() == []
        assert (await client.get("/api/backtests")).json() == []

    async def test_grid_over_the_cap_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        response = await client.post(
            "/api/backtest-sweeps",
            # 9 × 9 = 81 > MAX_SWEEP_POINTS(64)
            json=self._sweep_body(
                grid={"top_n": list(range(1, 10)), "lookback": list(range(10, 100, 10))}
            ),
        )
        assert response.status_code == 422
        assert "超过上限" in response.text

    async def test_empty_grid_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        await db_session.commit()

        response = await client.post("/api/backtest-sweeps", json=self._sweep_body(grid={}))
        assert response.status_code == 422


class TestSweepListing:
    async def test_grid_points_do_not_pollute_the_plain_backtest_list(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """一次扫描能生成几十行只差一格参数的 run;混进历史列表会把真正
        单独提交的回测全部挤走。"""
        await _seed_symbol(db_session)
        await db_session.commit()

        standalone = (await client.post("/api/backtests", json=_valid_body())).json()
        await client.post(
            "/api/backtest-sweeps",
            json=_valid_body(name="s", grid={"top_n": [1, 2, 3]}),
        )

        listed = (await client.get("/api/backtests")).json()
        assert [r["id"] for r in listed] == [standalone["id"]]

    async def test_progress_counts_are_derived_from_the_child_runs(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """**扫描表不存进度。** 存了就有"扫描说完成了、子任务其实还在跑"
        这种两份状态对不上的可能;这里现算,永远对得上。"""
        await _seed_symbol(db_session)
        await db_session.commit()

        created = (
            await client.post(
                "/api/backtest-sweeps",
                json=_valid_body(name="s", grid={"top_n": [1, 2, 3]}),
            )
        ).json()
        assert (created["completed_points"], created["failed_points"]) == (0, 0)

        detail = (await client.get(f"/api/backtest-sweeps/{created['id']}")).json()
        repo = BacktestRunRepository(db_session, (await seed_default_user(db_session)).id)
        await repo.mark_completed(detail["points"][0]["run_id"], finished_at=T0)
        await repo.mark_failed(detail["points"][1]["run_id"], error="炸了", finished_at=T0)
        await db_session.flush()

        after = (await client.get(f"/api/backtest-sweeps/{created['id']}")).json()
        assert after["total_points"] == 3
        assert after["completed_points"] == 1
        assert after["failed_points"] == 1
        assert after["points"][1]["error"] == "炸了"

    async def test_another_users_sweep_is_a_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """跨用户访问表现为"不存在",不是 403——403 会确认这个 id 真实存在
        且属于别人,那本身就是一条不该泄露的信息。"""
        from app.models.user import User
        from app.repositories.backtest import BacktestSweepRepository

        other = User(email="sweep-stranger@example.com", password_hash="unset")
        db_session.add(other)
        await db_session.flush()

        stranger = BacktestSweepRepository(db_session, other.id)
        sweep = await stranger.create_sweep(
            name="别人的", strategy_key="momentum_rotation", grid={}
        )
        await db_session.flush()

        assert (await client.get(f"/api/backtest-sweeps/{sweep.id}")).status_code == 404


class TestCostSweep:
    """成本轴与策略参数做笛卡尔积,每一格拿到自己的滑点/费率配置。"""

    async def _body(self, client: AsyncClient, db_session: AsyncSession, **extra: object) -> dict:
        from app.repositories.instrument import InstrumentRepository

        await InstrumentRepository(db_session).upsert_many([make_instrument()])
        await db_session.commit()
        return {
            "name": "cost-sweep",
            "strategy_key": "momentum_rotation",
            "strategy_params": {"top_n": 1, "lookback": 20, "rebalance": "1d"},
            "exchange": "gateio",
            "symbols": [BTC],
            "interval": "1h",
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-02-01T00:00:00Z",
            "initial_capital": "100000",
            "leverage": 1,
            "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075"},
            "slippage_config": {"bps": "5"},
            "grid": {"lookback": [20, 40]},
            **extra,
        }

    async def test_each_cost_point_gets_its_own_slippage_config(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """**这是整件事的要害。** 各格共用同一份配置的话,扫描出来的差异
        全来自策略参数,成本那一维根本没动过——而表上看不出来。"""
        body = await self._body(
            client, db_session, cost_grid={"slippage.bps": ["5", "20"]}
        )
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 201, response.text
        sweep_id = response.json()["id"]
        assert response.json()["total_points"] == 4  # 2 个 lookback × 2 档滑点

        detail = await client.get(f"/api/backtest-sweeps/{sweep_id}")
        seen = {
            (str(p["params"]["lookback"]), str(p["params"]["slippage.bps"]))
            for p in detail.json()["points"]
        }
        assert seen == {("20", "5"), ("20", "20"), ("40", "5"), ("40", "20")}

        # **必须验真正落库的 `slippage_config`,不能只验 params。**
        # 只看 params 的话,"成本取值被记下来了、但从没被应用到配置上"
        # 这种情况照样通过 —— 而那正是这个功能唯一会出的错:扫描照跑、
        # 每格数字都不一样(策略参数在变),成本那一维根本没动过。
        # 还原 `apply_cost_point` 之后原来那版断言全绿,这条才补上。
        from sqlalchemy import select

        from app.models.strategy import BacktestRun

        rows = (
            await db_session.execute(
                select(BacktestRun).where(BacktestRun.sweep_id == sweep_id)
            )
        ).scalars().all()
        assert {str(r.slippage_config["bps"]) for r in rows} == {"5", "20"}
        # 没被扫的字段每一格都该一样
        assert {r.fee_config["taker_fee"] for r in rows} == {"0.00075"}

    async def test_the_cost_axis_shows_up_as_a_column(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """成本轴要进 `sweep.grid` —— 结果表的列是按它渲染的,不进去的话
        用户看到几十行只在成本上不同的格子却没有一列能区分它们。"""
        body = await self._body(client, db_session, cost_grid={"slippage.bps": ["5", "20"]})
        sweep_id = (await client.post("/api/backtest-sweeps", json=body)).json()["id"]
        detail = await client.get(f"/api/backtest-sweeps/{sweep_id}")
        assert "slippage.bps" in detail.json()["grid"]
        assert "lookback" in detail.json()["grid"]

    async def test_no_cost_grid_behaves_exactly_as_before(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        body = await self._body(client, db_session)
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 201
        assert response.json()["total_points"] == 2
        assert response.json()["grid"] == {"lookback": [20, 40]}

    async def test_the_product_of_both_grids_hits_the_same_limit(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """**乘积才是真正要跑的回测次数。** 两张网格各自合法,乘起来远超上限
        —— 每个点都要把整个标的池的 K 线读出来跑一遍,那个上限的理由对成本轴
        一字不差地成立。"""
        body = await self._body(
            client, db_session,
            grid={"lookback": list(range(10, 110, 10))},          # 10 格
            cost_grid={"slippage.bps": [str(i) for i in range(1, 11)]},  # 10 档
        )
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 422
        assert "100" in response.text

    async def test_an_unsweepable_field_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        body = await self._body(client, db_session, cost_grid={"initial_capital": ["1", "2"]})
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 422
        assert "initial_capital" in response.text


class TestWindowSweep:
    """多窗口样本外:同一份配置在若干段互不重叠的区间上各跑一次。"""

    async def _body(self, db_session: AsyncSession, **extra: object) -> dict:
        from app.repositories.instrument import InstrumentRepository

        await InstrumentRepository(db_session).upsert_many([make_instrument()])
        await db_session.commit()
        return {
            "name": "oos-sweep",
            "strategy_key": "momentum_rotation",
            "strategy_params": {"top_n": 1, "lookback": 20, "rebalance": "1d"},
            "exchange": "gateio",
            "symbols": [BTC],
            "interval": "1h",
            "start": "2025-01-01T00:00:00Z",
            "end": "2026-01-01T00:00:00Z",
            "initial_capital": "100000",
            "leverage": 1,
            "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075"},
            "slippage_config": {"bps": "5"},
            "grid": {"lookback": [20, 40]},
            **extra,
        }

    async def test_each_window_run_gets_its_own_start_and_end(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """**这是整件事的要害。** 每段必须用自己的区间落库;都用 `body.start`
        /`body.end` 的话,三段跑的是同一段历史,表上却标着三个不同的窗口——
        它会显示成"每一段都稳",而实际上根本没有分段。"""
        body = await self._body(db_session, window_count=3)
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 201, response.text
        sweep_id = response.json()["id"]
        assert response.json()["total_points"] == 6  # 2 个 lookback × 3 段

        runs = list(
            (
                await db_session.execute(
                    select(BacktestRun)
                    .where(BacktestRun.sweep_id == sweep_id)
                    .order_by(BacktestRun.id)
                )
            ).scalars()
        )
        spans = {(r.start, r.end) for r in runs}
        assert len(spans) == 3, "六个 run 应该只有三种区间(每种被两个 lookback 用)"

        ordered = sorted(spans)
        assert ordered[0][0] == datetime(2025, 1, 1, tzinfo=UTC)
        assert ordered[-1][1] == datetime(2026, 1, 1, tzinfo=UTC)
        # 相邻两段不能共用边界那根 bar —— 自称样本外的东西不该有重叠样本。
        for (_, prev_end), (next_start, _) in pairwise(ordered):
            assert prev_end < next_start

    async def test_the_window_column_shows_up_in_the_grid_and_in_every_point(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        body = await self._body(db_session, window_count=2)
        sweep_id = (await client.post("/api/backtest-sweeps", json=body)).json()["id"]

        detail = (await client.get(f"/api/backtest-sweeps/{sweep_id}")).json()
        assert len(detail["grid"]["window"]) == 2
        labels = {p["params"]["window"] for p in detail["points"]}
        assert labels == set(detail["grid"]["window"])
        assert all(lb.startswith(("1/2 ", "2/2 ")) for lb in labels)

    async def test_a_single_window_is_byte_identical_to_not_using_the_feature(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """默认值必须什么都不改:没有窗口列,`params` 里没有多出来的键,
        区间还是原来那一段。"""
        body = await self._body(db_session, window_count=1)
        sweep_id = (await client.post("/api/backtest-sweeps", json=body)).json()["id"]

        detail = (await client.get(f"/api/backtest-sweeps/{sweep_id}")).json()
        assert "window" not in detail["grid"]
        assert all("window" not in p["params"] for p in detail["points"])

        runs = list(
            (
                await db_session.execute(
                    select(BacktestRun).where(BacktestRun.sweep_id == sweep_id)
                )
            ).scalars()
        )
        assert {(r.start, r.end) for r in runs} == {
            (datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC))
        }
        assert all(WINDOW_AXIS not in r.params for r in runs)

    async def test_windows_multiply_with_the_cost_grid_against_the_same_cap(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        # 2 个 lookback × 2 档滑点 × 3 段 = 12 个点,三条轴一起相乘。
        body = await self._body(
            db_session, window_count=3, cost_grid={"slippage.bps": ["5", "20"]}
        )
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 201, response.text
        assert response.json()["total_points"] == 12

    async def test_the_cap_counts_the_product_not_each_axis_separately(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        # 8 × 4 × 6 = 192 > 64。三条轴分开看没有一条超限。
        body = await self._body(
            db_session,
            window_count=6,
            grid={"lookback": [5, 10, 20, 40, 60, 80, 100, 120]},
            cost_grid={"slippage.bps": ["0", "5", "10", "20"]},
        )
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 422
        assert "192" in response.json()["detail"]

    async def test_it_refuses_windows_too_short_to_warm_up_in(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        body = await self._body(
            db_session, window_count=6, end="2025-01-20T00:00:00Z"
        )
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 422
        assert "预热" in response.json()["detail"]

    async def test_a_strategy_param_named_window_is_rejected_not_silently_shadowed(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """今天没有哪个策略有叫 window 的参数,但真加了一个又恰好被扫,
        那一列会显示成窗口标签而列名还写着参数名——在表上完全看不出来。"""
        body = await self._body(
            db_session, window_count=3, grid={"lookback": [20], "window": [1, 2]}
        )
        response = await client.post("/api/backtest-sweeps", json=body)
        assert response.status_code == 422
        assert "同名" in response.json()["detail"]


class TestSweepPointsCarryTheirOwnRange:
    """每个格点回自己实际跑的区间。

    **前端要靠它算基准。** "这一段是不是正收益"多半只是在问行情涨没涨;
    "这组参数在这一段跑赢基准了吗"才是 alpha 的问题,而后者需要知道这一格
    对应的确切区间。**不解析窗口标签**——那是给人看的显示文本,拿它做计算
    是在埋一颗改文案就炸的雷。
    """

    async def test_each_window_point_reports_its_own_span(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        from app.repositories.instrument import InstrumentRepository

        await InstrumentRepository(db_session).upsert_many([make_instrument()])
        await db_session.commit()
        body = {
            "name": "range-check", "strategy_key": "momentum_rotation",
            "strategy_params": {"top_n": 1, "lookback": 20, "rebalance": "1d"},
            "exchange": "gateio", "symbols": [BTC], "interval": "1h",
            "start": "2025-01-01T00:00:00Z", "end": "2026-01-01T00:00:00Z",
            "initial_capital": "100000", "leverage": 1,
            "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075"},
            "slippage_config": {"bps": "5"},
            "grid": {"lookback": [20]}, "window_count": 3,
        }
        sweep_id = (await client.post("/api/backtest-sweeps", json=body)).json()["id"]
        points = (await client.get(f"/api/backtest-sweeps/{sweep_id}")).json()["points"]

        spans = sorted((p["start"], p["end"]) for p in points)
        assert len(spans) == 3
        assert len({s for s, _ in spans}) == 3, "三个格点应当有三个不同的起点"
        assert spans[0][0].startswith("2025-01-01")
        assert spans[-1][1].startswith("2026-01-01")

    async def test_a_single_window_sweep_reports_the_configured_span(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        from app.repositories.instrument import InstrumentRepository

        await InstrumentRepository(db_session).upsert_many([make_instrument()])
        await db_session.commit()
        body = {
            "name": "single", "strategy_key": "momentum_rotation",
            "strategy_params": {"top_n": 1, "lookback": 20, "rebalance": "1d"},
            "exchange": "gateio", "symbols": [BTC], "interval": "1h",
            "start": "2025-01-01T00:00:00Z", "end": "2026-01-01T00:00:00Z",
            "initial_capital": "100000", "leverage": 1,
            "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075"},
            "slippage_config": {"bps": "5"},
            "grid": {"lookback": [20, 40]},
        }
        sweep_id = (await client.post("/api/backtest-sweeps", json=body)).json()["id"]
        points = (await client.get(f"/api/backtest-sweeps/{sweep_id}")).json()["points"]
        assert all(p["start"].startswith("2025-01-01") for p in points)
        assert all(p["end"].startswith("2026-01-01") for p in points)
