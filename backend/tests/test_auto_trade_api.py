"""模拟盘自动调仓配置 REST API(Phase D)。

只测配置的增删查 + 熔断复位这一层接线与校验——真正的调仓执行在
`app.worker.run_auto_trading` 里跑,不在这层测(与 `test_ml_model_api.py`
"HTTP 层只验证提交/校验/查询"同一个分层原则)。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auto_trade import _session
from app.domain.enums import MarginMode, PositionMode
from app.main import app
from app.models.ml import MLAlgorithm, MLModelStatus
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.trading import TradingRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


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


async def _make_account(session: AsyncSession, user_id: int) -> int:
    account = await TradingRepository(session).create_account(
        user_id=user_id, name="api-test", settle_currency="USDT",
        wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await session.commit()
    return account.id


async def _make_universe(session: AsyncSession, user_id: int) -> int:
    universe = await UniverseRepository(session, user_id).get_or_create_adhoc([], T0)
    await session.commit()
    return universe.id


async def _make_live_account(
    session: AsyncSession,
    user_id: int,
    *,
    margin_mode: MarginMode = MarginMode.CROSS,
    verified: bool = True,
) -> int:
    trading_repo = TradingRepository(session)
    account = await trading_repo.create_live_account(
        user_id=user_id, name="gateio-live", exchange="gateio", settle_currency="USDT",
        margin_mode=margin_mode, position_mode=PositionMode.ONE_WAY,
        maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await trading_repo.upsert_credentials(
        account.id, api_key_encrypted="x", api_secret_encrypted="y", is_testnet=True,
    )
    if verified:
        await trading_repo.mark_credentials_verified(account.id, ts=datetime.now(UTC))
    await session.commit()
    return account.id


async def _make_model(
    session: AsyncSession, user_id: int, universe_id: int, *, status: MLModelStatus = MLModelStatus.COMPLETED
) -> int:
    repo = MLModelRunRepository(session, user_id)
    run = await repo.create_run(
        name="api-test-model", algorithm=MLAlgorithm.RIDGE, feature_factor_names=["momentum_7"],
        target_horizon=1, universe_id=universe_id, interval="1h",
        train_start=T0, train_end=T0 + 10 * HOUR, val_start=T0 + 10 * HOUR, val_end=T0 + 20 * HOUR,
        sample_interval_hours=4, hyperparams={},
    )
    if status is MLModelStatus.COMPLETED:
        await repo.mark_completed(run.id, artifact_path="/dev/null", finished_at=datetime.now(UTC))
    await session.commit()
    return run.id


def _valid_body(model_id: int, universe_id: int, **overrides: object) -> dict:
    body = {
        "model_id": model_id, "universe_id": universe_id, "enabled": True,
        "top_n": 3, "allow_short": False, "leverage_cap": "1", "interval": "1h",
        "min_rebalance_interval_minutes": 60, "margin_buffer": "0.10", "min_weight_change": "0.005",
    }
    body.update(overrides)
    return body


class TestUpsertValidation:
    async def test_unknown_model_is_404(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)

        response = await client.put(
            f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(999_999, universe_id)
        )
        assert response.status_code == 404

    async def test_model_not_completed_is_422(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id, status=MLModelStatus.PENDING)

        response = await client.put(
            f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(model_id, universe_id)
        )
        assert response.status_code == 422

    async def test_unknown_universe_is_404(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        response = await client.put(
            f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(model_id, 999_999)
        )
        assert response.status_code == 404

    async def test_unknown_account_is_404(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        response = await client.put(
            "/api/paper/accounts/999999/auto-trade", json=_valid_body(model_id, universe_id)
        )
        assert response.status_code == 404

    async def test_live_account_missing_max_notional_per_tick_is_422_when_enabling(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """实盘 Phase 4——开启(`enabled=True`)自动调仓必须显式设置
        `max_notional_per_tick`,这是直接决定单次调仓亏损上限的数字,
        不给默认值(见 `AutoTradeConfig.max_notional_per_tick` 的文档
        字符串)。"""
        user = await seed_default_user(db_session)
        live_id = await _make_live_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        response = await client.put(
            f"/api/paper/accounts/{live_id}/auto-trade", json=_valid_body(model_id, universe_id)
        )

        assert response.status_code == 422
        assert "max_notional_per_tick" in response.json()["detail"]

    async def test_live_account_isolated_margin_mode_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """`LiveTradingEngine` 拿不到逐仓保证金的可靠数据(ccxt 统一层
        没有对应字段),`used_margin()` 在逐仓模式下会把已用保证金算成 0,
        让调仓器误以为账户有远超实际的可用保证金——不能放行。"""
        user = await seed_default_user(db_session)
        live_id = await _make_live_account(db_session, user.id, margin_mode=MarginMode.ISOLATED)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        response = await client.put(
            f"/api/paper/accounts/{live_id}/auto-trade",
            json=_valid_body(
                model_id, universe_id, max_notional_per_tick="10000",
                max_drawdown_pct="0.15", max_daily_loss_pct="0.10",
            ),
        )

        assert response.status_code == 422
        assert "逐仓" in response.json()["detail"]

    async def test_live_account_never_tested_connection_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        live_id = await _make_live_account(db_session, user.id, verified=False)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        response = await client.put(
            f"/api/paper/accounts/{live_id}/auto-trade",
            json=_valid_body(
                model_id, universe_id, max_notional_per_tick="10000",
                max_drawdown_pct="0.15", max_daily_loss_pct="0.10",
            ),
        )

        assert response.status_code == 422
        assert "测试" in response.json()["detail"]

    async def test_live_account_with_all_prerequisites_met_succeeds(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        live_id = await _make_live_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        response = await client.put(
            f"/api/paper/accounts/{live_id}/auto-trade",
            json=_valid_body(
                model_id, universe_id, max_notional_per_tick="10000",
                max_drawdown_pct="0.15", max_daily_loss_pct="0.10",
            ),
        )

        assert response.status_code == 200, response.text
        assert Decimal(response.json()["max_notional_per_tick"]) == Decimal(10000)

    async def test_live_account_draft_config_skips_the_live_prerequisites(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """`enabled=False` 的草稿配置不用满足实盘专属前提——用户应该能先
        把模型/标的池配好、后面再回来点开启,不必一步到位。"""
        user = await seed_default_user(db_session)
        live_id = await _make_live_account(db_session, user.id, verified=False)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        response = await client.put(
            f"/api/paper/accounts/{live_id}/auto-trade",
            json=_valid_body(model_id, universe_id, enabled=False),
        )

        assert response.status_code == 200, response.text
        assert response.json()["enabled"] is False

    async def test_non_positive_leverage_cap_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        response = await client.put(
            f"/api/paper/accounts/{account_id}/auto-trade",
            json=_valid_body(model_id, universe_id, leverage_cap="0"),
        )
        assert response.status_code == 422


class TestUpsertGetDelete:
    async def test_full_round_trip(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)

        created = await client.put(
            f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(model_id, universe_id, top_n=5)
        )
        assert created.status_code == 200, created.text
        assert created.json()["top_n"] == 5
        assert created.json()["enabled"] is True
        assert created.json()["kill_switch_tripped"] is False

        fetched = await client.get(f"/api/paper/accounts/{account_id}/auto-trade")
        assert fetched.status_code == 200
        assert fetched.json()["top_n"] == 5

        updated = await client.put(
            f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(model_id, universe_id, top_n=7)
        )
        assert updated.status_code == 200
        assert updated.json()["top_n"] == 7

        deleted = await client.delete(f"/api/paper/accounts/{account_id}/auto-trade")
        assert deleted.status_code == 204

        gone = await client.get(f"/api/paper/accounts/{account_id}/auto-trade")
        assert gone.status_code == 404

    async def test_get_before_any_config_is_404(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)

        response = await client.get(f"/api/paper/accounts/{account_id}/auto-trade")
        assert response.status_code == 404

    async def test_delete_before_any_config_is_404(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)

        response = await client.delete(f"/api/paper/accounts/{account_id}/auto-trade")
        assert response.status_code == 404


class TestResetKillSwitch:
    async def test_clears_a_tripped_kill_switch(self, client: AsyncClient, db_session: AsyncSession) -> None:
        from app.repositories.auto_trade import AutoTradeRepository

        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)
        await client.put(f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(model_id, universe_id))

        await AutoTradeRepository(db_session).trip_kill_switch(account_id, reason="manual test")
        await db_session.commit()

        tripped = await client.get(f"/api/paper/accounts/{account_id}/auto-trade")
        assert tripped.json()["kill_switch_tripped"] is True

        reset = await client.post(f"/api/paper/accounts/{account_id}/auto-trade/reset-kill-switch")
        assert reset.status_code == 200
        assert reset.json()["kill_switch_tripped"] is False
        assert reset.json()["kill_switch_reason"] is None

    async def test_reset_on_a_never_configured_account_is_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)

        response = await client.post(f"/api/paper/accounts/{account_id}/auto-trade/reset-kill-switch")
        assert response.status_code == 404


class TestListRuns:
    async def test_returns_recorded_runs(self, client: AsyncClient, db_session: AsyncSession) -> None:
        from app.repositories.auto_trade import AutoTradeRepository

        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)
        await client.put(f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(model_id, universe_id))

        await AutoTradeRepository(db_session).record_run(
            account_id, ts=T0, target_weights={"BTC": "1"}, achieved_weights={"BTC": "0.99"},
            skipped=[], scaled_down=None, order_count=1, error=None,
        )
        await db_session.commit()

        response = await client.get(f"/api/paper/accounts/{account_id}/auto-trade/runs")
        assert response.status_code == 200
        body = response.json()
        assert len(body) == 1
        assert body[0]["order_count"] == 1

    async def test_a_run_that_never_scored_says_so_instead_of_faking_zeros(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """标的池为空、熔断这些轮次压根没走到打分那一步——给它们编一个
        全 0 的摘要,会和"模型正常工作但此刻没有观点"混成一回事。"""
        from app.repositories.auto_trade import AutoTradeRepository

        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)
        await client.put(f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(model_id, universe_id))

        run = await AutoTradeRepository(db_session).record_run(
            account_id, ts=T0, target_weights={}, achieved_weights={},
            skipped=[], scaled_down=None, order_count=0, error="标的池为空",
        )
        await db_session.commit()

        body = (await client.get(f"/api/paper/accounts/{account_id}/auto-trade/runs")).json()
        assert body[0]["score_summary"] is None

        # 409 而不是 404:这一轮确实存在,只是没有分可看——两件事得分得清。
        detail = await client.get(
            f"/api/paper/accounts/{account_id}/auto-trade/runs/{run.id}/scores"
        )
        assert detail.status_code == 409

    async def test_summarises_the_scores_and_serves_the_raw_ones_separately(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """列表页给形状,详情页给原始分。一个 100 标的的池子 × 50 轮就是
        5000 个浮点数,不该塞进列表接口。"""
        from app.repositories.auto_trade import AutoTradeRepository

        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        universe_id = await _make_universe(db_session, user.id)
        model_id = await _make_model(db_session, user.id, universe_id)
        await client.put(f"/api/paper/accounts/{account_id}/auto-trade", json=_valid_body(model_id, universe_id))

        run = await AutoTradeRepository(db_session).record_run(
            account_id, ts=T0, target_weights={"BTC": "1"}, achieved_weights={"BTC": "1"},
            skipped=[], scaled_down=None, order_count=1, error=None,
            scores={"BTC": 0.9, "ETH": 0.1, "SOL": -0.4}, model_id=model_id,
        )
        await db_session.commit()

        body = (await client.get(f"/api/paper/accounts/{account_id}/auto-trade/runs")).json()
        summary = body[0]["score_summary"]
        assert summary["universe_size"] == 3
        assert summary["selected_size"] == 1
        assert summary["top_symbol"] == "BTC"
        assert summary["bottom_symbol"] == "SOL"
        assert body[0]["model_id"] == model_id
        # 列表接口不带原始打分。
        assert "scores" not in body[0]

        detail = await client.get(
            f"/api/paper/accounts/{account_id}/auto-trade/runs/{run.id}/scores"
        )
        assert detail.status_code == 200
        payload = detail.json()
        # 落选的分同样要给出来——没有它们就答不出"第 2 名差多少"。
        assert [row[0] for row in payload["scores"]] == ["BTC", "ETH", "SOL"]
        assert payload["selected"] == ["BTC"]
        assert payload["model_id"] == model_id

    async def test_a_run_belonging_to_another_account_is_not_readable(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """只按 run_id 查的话,任何知道 id 的人都能读到别人账户的调仓决策。"""
        from app.repositories.auto_trade import AutoTradeRepository

        user = await seed_default_user(db_session)
        mine = await _make_account(db_session, user.id)
        theirs = await _make_account(db_session, user.id)
        run = await AutoTradeRepository(db_session).record_run(
            theirs, ts=T0, target_weights={"BTC": "1"}, achieved_weights={"BTC": "1"},
            skipped=[], scaled_down=None, order_count=1, error=None,
            scores={"BTC": 0.9}, model_id=None,
        )
        await db_session.commit()

        response = await client.get(
            f"/api/paper/accounts/{mine}/auto-trade/runs/{run.id}/scores"
        )
        assert response.status_code == 404


# 跨用户越权测试(GET/PUT/DELETE/reset-kill-switch 四个端点)在
# `test_auth.py::TestCrossUserIsolation::test_user_cannot_touch_another_users_auto_trade_config`
# 里——那边用的是真实多用户模式 + 真实 token,不是单用户模式下没法伪造出
# 第二个请求身份的场景,这类测试放在鉴权套件而不是这里更准确。
