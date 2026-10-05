"""数据库相关测试的公共 fixture。

**测试跑在独立的数据库上**(`<主库名>_test`),不与开发库共用。

这不是洁癖:最初共用开发库时,一次真实的 CLI 回填往库里写了 2 万行 K 线,
测试用的假数据恰好落在被覆盖的时间区间内,`ON CONFLICT` 把它们全部跳过——
测试于是失败,失败原因却与被测代码毫无关系。**测试结果不该取决于你昨天
回填过什么。**

需要 docker-compose 的 postgres 服务正在运行(见 backend/.env 的连接配置)。
测试库会在首次运行时自动创建并执行迁移。
"""

import os
import subprocess
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings

BACKEND_ROOT = Path(__file__).parent.parent


def _test_database_name() -> str:
    return f"{get_settings().postgres_db}_test"


#: 测试专用的 Redis 逻辑库号。与 Postgres 侧 `<db>_test` 同一条理由:
#: 常驻服务(实时行情采集器 `qt-collector`)一直在往 0 号库写
#: `last_trade:*`/`mark_price:*`,测试往同一批键上写夹具就会被它覆盖 ——
#: **实测三条用真实 Redis 的测试因此变红,而报错看起来完全像代码问题。**
#: Redis 默认有 16 个逻辑库,15 号留给测试,不与任何服务重叠。
TEST_REDIS_DB = 15


# **必须改环境变量,不能只改那个缓存单例。** 第一版写的是
# `object.__setattr__(get_settings(), "redis_db", 15)`,看起来生效(测试里
# 打印 `redis_url` 确实是 `/15`),但**四个测试文件会调用
# `get_settings.cache_clear()`**(test_auto_trading_service / test_factor_lookup /
# test_worker_auto_trading / test_ml_factor_api),清完之后 `Settings()` 从环境
# 变量重建 —— `REDIS_DB` 没设,于是**悄悄退回 0 号库**,和常驻的行情采集器
# 撞在同一批键上。
#
# 这正好解释了当时那个"每次红的不是同一批"的现象:哪些文件受影响,取决于
# 收集顺序里哪个 `cache_clear()` 先跑。改成在**任何 Settings 被构造之前**
# 写进环境变量,重建也就带得上了。
#
# **用赋值而不是 `setdefault`。** `setdefault` 意味着"环境里已经有 REDIS_DB
# 就听它的"—— 而如果哪台机器上恰好有 `REDIS_DB=0`,测试就会不声不响地回到
# 和常驻服务共用一个库的状态,也就是刚修掉的那个 bug 原样复活。**测试隔离
# 不该能被环境变量顺手关掉。**
os.environ["REDIS_DB"] = str(TEST_REDIS_DB)
get_settings.cache_clear()


def _admin_dsn() -> str:
    """连到 `postgres` 维护库——CREATE DATABASE 不能在目标库自身上执行。"""
    settings = get_settings()
    return (
        f"postgresql+asyncpg://{settings.postgres_user}:{settings.postgres_password}"
        f"@{settings.postgres_host}:{settings.postgres_port}/postgres"
    )


def _test_dsn() -> str:
    settings = get_settings()
    return (
        f"postgresql+asyncpg://{settings.postgres_user}:{settings.postgres_password}"
        f"@{settings.postgres_host}:{settings.postgres_port}/{_test_database_name()}"
    )


async def _ensure_test_database_exists() -> None:
    from sqlalchemy import text

    # AUTOCOMMIT:CREATE DATABASE 不允许出现在事务块里。
    engine = create_async_engine(_admin_dsn(), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            exists = await conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": _test_database_name()},
            )
            if not exists:
                await conn.execute(text(f'CREATE DATABASE "{_test_database_name()}"'))
    finally:
        await engine.dispose()


def _run_migrations_on_test_database() -> None:
    """在测试库上执行真实的 Alembic 迁移。

    刻意不用 `Base.metadata.create_all()`:那样建出的 schema 与迁移脚本可能
    悄悄分叉(尤其 hypertable 与压缩策略是迁移里的原始 SQL,ORM 元数据
    根本不知道它们的存在)。跑真迁移顺带也验证了迁移本身可用。
    """
    env = {**os.environ, "POSTGRES_DB": _test_database_name()}
    subprocess.run(
        ["uv", "run", "alembic", "upgrade", "head"],
        cwd=BACKEND_ROOT,
        env=env,
        check=True,
        capture_output=True,
    )


@pytest.fixture(scope="session", autouse=True)
def _prepared_test_database() -> Generator[None, None, None]:
    """整个测试会话开始前把测试库准备好(创建 + 迁移),只做一次。"""
    import asyncio

    asyncio.run(_ensure_test_database_exists())
    _run_migrations_on_test_database()
    yield


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """每个测试跑在独立事务里,结束后回滚。

    `join_transaction_mode="create_savepoint"` 让被测代码内部的
    `session.commit()` 只落到 SAVEPOINT,外层事务在 fixture 结束时统一回滚——
    因此即使被测服务自己提交,测试之间也互不污染。
    """
    engine = create_async_engine(_test_dsn())
    async with engine.connect() as conn:
        await conn.begin()
        session_factory = async_sessionmaker(
            bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        async with session_factory() as session:
            yield session
        await conn.rollback()
    await engine.dispose()


async def seed_last_trade(
    redis: Any, exchange: str, symbol: str, price: str, *, qty: str = "1"
) -> None:
    """往 Redis 里播一条**鲜活的**成交记录,形状与采集器写的完全一致。

    **存在的理由是"假件必须忠于生产"。** 各测试文件原本各写各的,普遍只
    `hset(key, "price", p)` 一个字段——而生产里 `RealtimeCollector._consume_trades`
    写的是 exchange/symbol/price/qty/ts/**received_at** 六个字段,
    `paper_engine._current_price` 正是靠 `received_at` 判断这条行情有多旧、
    旧了就改用标记价(见 `test_paper_engine.py::TestStalePriceIsNotUsed`)。
    少了它,测的就是一条生产中不存在的路径:一条永远"没有时间戳"的行情。

    这轮里同一个毛病已经咬过两次(假仓储没有 `session`,采集器漏掉的提交
    因此永远看不见),所以这次把形状收口到一个地方,而不是在每个调用点
    各补一句。

    `received_at` 一律是**当下**:生产里它就是本地收到的那一刻,测试要表达的
    也正是"行情流是活的"。需要构造陈旧数据的用例自己写(那是被测行为本身)。
    """
    from app.services.realtime import LAST_TRADE_KEY

    now = datetime.now(UTC)
    await redis.hset(
        LAST_TRADE_KEY.format(exchange=exchange, symbol=symbol),
        mapping={
            "exchange": exchange, "symbol": symbol, "price": str(price), "qty": qty,
            "ts": now.isoformat(), "received_at": now.isoformat(),
        },
    )


async def seed_mark_price(redis: Any, exchange: str, symbol: str, price: str) -> None:
    """标记价版本的 `seed_last_trade`,理由同上。"""
    from app.services.realtime import MARK_PRICE_KEY

    now = datetime.now(UTC)
    await redis.hset(
        MARK_PRICE_KEY.format(exchange=exchange, symbol=symbol),
        mapping={
            "exchange": exchange, "symbol": symbol, "mark_price": str(price),
            "index_price": "", "ts": now.isoformat(), "received_at": now.isoformat(),
        },
    )
