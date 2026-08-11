"""FastAPI 应用入口。"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.auth import router as auth_router
from app.api.auto_trade import router as auto_trade_router
from app.api.backtests import router as backtests_router
from app.api.factors import router as factors_router
from app.api.market import router as market_router
from app.api.ml_models import router as ml_models_router
from app.api.paper import router as paper_router
from app.api.universes import router as universes_router
from app.api.ws import router as ws_router
from app.config import get_settings
from app.db import check_database_connection
from app.redis_client import check_redis_connection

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
app.include_router(auto_trade_router)
app.include_router(universes_router)
app.include_router(factors_router)
app.include_router(ml_models_router)


@app.get("/health")
async def health() -> dict[str, bool | str]:
    db_ok = await check_database_connection()
    redis_ok = await check_redis_connection()
    status = "ok" if db_ok and redis_ok else "degraded"
    return {"status": status, "db": db_ok, "redis": redis_ok}
