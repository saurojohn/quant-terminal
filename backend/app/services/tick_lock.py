"""自动调仓 tick 的账户级互斥锁(实盘 Phase 5)。

**要防的具体场景:同一个账户的两轮 tick 并发跑,按同一份目标权重下两套单。**
三个事实叠在一起就会发生:

1. `AutoTradeRepository.update_last_run_at` 是在**全部下单完成之后**才写的
   (见 `app/worker.py::_run_auto_trading` 的成功分支)。
2. `is_due()` 判断"这个账户该不该跑"读的正是 `last_run_at`——于是在一轮
   长 tick 还没写回时间戳的整个期间,这个账户始终被判定为"该跑"。
3. `cron(run_auto_trading, minute=每 5 分钟)` 没有设 `timeout`(arq 的默认值
   就是 `None`,即永不超时)。

于是只要一轮 tick 因为交易所 API 挂起而超过 5 分钟,下一轮就会并发进来,
把同一份调仓计划再执行一遍。arq 的 `unique=True` 挡不住这个:它保证的是
"多个 worker 在**同一个调度时刻**只入队一个 job",而 12:00 和 12:05 是两个
不同的调度时刻、两个不同的 job_id。

**为什么用 Redis 锁而不是"进 tick 就先写 last_run_at":** 后者看起来更简单,
但它把"上次真的调过仓的时间"这个语义弄脏了——tick 中途失败时,
`last_run_at` 会停在一个其实什么都没做成的时刻,`is_due()` 之后就会以为
刚调过仓而跳过真正该做的那一次。锁是独立的并发控制,不去污染业务字段。

**锁带 TTL 且必须比任何一次正常 tick 长得多。** 进程被 SIGKILL 掉时没机会
释放锁,只能靠 TTL 自动过期;TTL 太短则一轮慢 tick 还没跑完锁就没了,等于
没锁。
"""

import uuid

from redis.asyncio import Redis

AUTO_TRADE_TICK_LOCK_KEY = "auto_trade:tick:{account_id}"

AUTO_TRADE_TICK_LOCK_TTL_SECONDS = 900
"""15 分钟。远大于任何一次正常 tick(通常几秒到几十秒),因为这个值真正
要覆盖的是最坏情况:进程被强杀、锁没来得及释放,下一轮 tick 要等它自然
过期。宁可让一个账户多停一会儿,也不要在上一轮可能还在下单时放第二轮进来。"""

_RELEASE_IF_OWNED = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""
"""**只删自己持有的那把锁。** 直接 `DEL` 有一个真实的竞态:如果本轮 tick 跑
得太久、锁已经 TTL 过期,另一轮 tick 可能已经拿到了新锁——这时无脑 DEL 会
把**别人的**锁删掉,于是第三轮 tick 又能进来,并发就此发生。比对 token 再删
必须是原子的,所以走 Lua。"""


async def acquire_tick_lock(redis: Redis, account_id: int) -> str | None:
    """尝试拿到这个账户的 tick 锁。拿到返回 token(释放时要用),没拿到
    返回 `None`——调用方据此跳过本轮,而不是等待:tick 是定时任务,等锁
    还不如直接让下一个调度周期再来。"""
    token = uuid.uuid4().hex
    acquired = await redis.set(
        AUTO_TRADE_TICK_LOCK_KEY.format(account_id=account_id),
        token,
        nx=True,
        ex=AUTO_TRADE_TICK_LOCK_TTL_SECONDS,
    )
    return token if acquired else None


async def release_tick_lock(redis: Redis, account_id: int, token: str) -> None:
    """释放锁。见 `_RELEASE_IF_OWNED`:只有 token 对得上才删。"""
    await redis.eval(  # type: ignore[misc]
        _RELEASE_IF_OWNED, 1, AUTO_TRADE_TICK_LOCK_KEY.format(account_id=account_id), token
    )
