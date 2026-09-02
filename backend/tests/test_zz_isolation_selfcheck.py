"""测试套必须能证明**自己确实被隔离了**。

**这个文件是照着一个真实事故补的,而事故的性质是"隔离失效是无声的"。**

原先的隔离写法改的是 `get_settings()` 那个 `lru_cache` 单例;而有四个测试
文件会调用 `get_settings.cache_clear()`,清完之后 `Settings()` 从环境变量
重建,`REDIS_DB` 没设就**悄悄退回 0 号库**,和常驻的行情采集器撞在同一批
键上。表现是全量随机红 1–4 条、每次还不是同一批(取决于收集顺序里哪个
`cache_clear()` 先跑),而每一条的报错都长得像功能缺陷
(`settled=1 != 0`、`isolated_margin` 对不上)。

**没有任何一条测试在检查"隔离本身是不是还成立"**,所以它坏了整整一段时间
都只表现为"偶尔有点 flaky"。这个文件补的就是那一条。

文件名带 `zz` 前缀是为了在**非随机顺序下排在最后**:它要验的是"跑完这么多
文件、经历过若干次 `cache_clear()` 之后,隔离**依然**成立"。
"""

import os

from app.config import get_settings
from tests.conftest import TEST_REDIS_DB, _test_database_name


def test_redis_is_still_isolated_after_everything_else_ran() -> None:
    """**这一条是整个自检的重点。** 前面的文件里有四处 `cache_clear()`,
    隔离必须能扛过它们。"""
    assert get_settings().redis_db == TEST_REDIS_DB
    assert get_settings().redis_url.endswith(f"/{TEST_REDIS_DB}")


def test_redis_isolation_survives_another_cache_clear() -> None:
    """就地再清一次缓存,隔离仍要成立 —— 这正是原先那版失效的地方。"""
    get_settings.cache_clear()
    assert get_settings().redis_db == TEST_REDIS_DB


def test_the_test_suite_never_runs_on_the_service_redis_db() -> None:
    """0 号库是常驻服务(采集器/backend/worker)在用的。**测试绝不能落到那里。**"""
    assert get_settings().redis_db != 0, (
        "测试连到了 0 号库 —— 那是常驻服务在写的库,"
        "会和实时行情采集器抢同一批 last_trade/mark_price 键"
    )


def test_the_isolation_is_not_defeatable_by_the_ambient_environment() -> None:
    """环境变量必须是被**赋值**的,不是 `setdefault`。

    如果哪台机器上恰好有 `REDIS_DB=0`,`setdefault` 会听它的,于是隔离在那台
    机器上静默失效 —— 而这正是刚修掉的那个 bug 的形状。
    """
    assert os.environ.get("REDIS_DB") == str(TEST_REDIS_DB)


def test_postgres_is_isolated_too() -> None:
    """顺带把 Postgres 那侧也钉住 —— 它一直是对的,但同样没有测试在守。"""
    assert _test_database_name().endswith("_test")
    assert get_settings().postgres_db != _test_database_name()
