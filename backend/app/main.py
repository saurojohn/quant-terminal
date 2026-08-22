"""FastAPI 应用入口。"""

from fastapi import FastAPI, Response, status
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CONTENT_TYPE_LATEST

from app.api.auth import router as auth_router
from app.api.auto_trade import router as auto_trade_router
from app.api.backtests import router as backtests_router
from app.api.emergency import router as emergency_router
from app.api.factors import router as factors_router
from app.api.live_accounts import router as live_accounts_router
from app.api.market import router as market_router
from app.api.ml_models import router as ml_models_router
from app.api.paper import router as paper_router
from app.api.reconciliation import router as reconciliation_router
from app.api.universes import router as universes_router
from app.api.ws import router as ws_router
from app.config import get_settings
from app.db import check_database_connection
from app.observability.logging import configure_logging
from app.observability.metrics import refresh_live_subscription_gauges, render_latest
from app.redis_client import check_redis_connection

configure_logging(get_settings().log_level, get_settings().log_format)

app = FastAPI(title="加密货币期货量化终端 API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(auth_router)
app.include_router(market_router)
app.include_router(ws_router)
app.include_router(backtests_router)
app.include_router(paper_router)
app.include_router(live_accounts_router)
app.include_router(auto_trade_router)
app.include_router(universes_router)
app.include_router(factors_router)
app.include_router(ml_models_router)
app.include_router(emergency_router)
app.include_router(reconciliation_router)


@app.get("/health")
async def health(response: Response) -> dict[str, bool | str]:
    """依赖健康探针。

    **降级时返回 503,不是 200。** 这个端点的读者不只是人——docker-compose
    的 healthcheck、反向代理/负载均衡器、编排器都只看状态码。数据库或
    Redis 断了却仍然回 200,等于告诉编排器"这个实例可以继续接流量",
    而它此刻其实处理不了任何一个真实请求;响应体里那句 `"degraded"`
    没有任何自动化会去读。
    """
    db_ok = await check_database_connection()
    redis_ok = await check_redis_connection()
    healthy = db_ok and redis_ok
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ok" if healthy else "degraded", "db": db_ok, "redis": redis_ok}


@app.get("/metrics")
async def metrics() -> Response:
    """Prometheus 抓取端点(实盘 Phase 5)。见 `app/observability/metrics.py`
    对指标选取标准的说明。"""
    if not get_settings().metrics_enabled:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    # 订阅相关的两个 gauge 由抓取端现算——它们描述的是跨进程的全局状态,
    # 靠 listener 进程自己写的话这边永远读到 0(见 metrics 模块的说明)。
    await refresh_live_subscription_gauges()
    return Response(content=render_latest(), media_type=CONTENT_TYPE_LATEST)
