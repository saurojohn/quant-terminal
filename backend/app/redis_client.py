"""Redis 连接管理。用于实时行情缓存与 pub/sub。"""

from functools import lru_cache

from redis.asyncio import Redis

from app.config import get_settings


@lru_cache
def get_redis() -> Redis:
    settings = get_settings()
    redis: Redis = Redis.from_url(settings.redis_url, decode_responses=True)
    return redis


async def check_redis_connection() -> bool:
    """健康检查用:确认能连上 Redis。"""
    try:
        return bool(await get_redis().ping())
    except Exception:  # noqa: BLE001 — 健康检查:任何故障都判定为不健康
        return False
