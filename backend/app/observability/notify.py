"""告警通知(实盘 Phase 5)。

**存在理由:有几类事件是"必须有人现在就知道",而日志和指标都做不到这件事。**
`SUBMISSION_UNKNOWN`(提交结果不确定、可能已经在交易所成立了一笔我们不
知道的订单)、自动调仓熔断、持仓与交易所对不上——这三件事发生时,系统
已经停下来等人介入了,而人不会一直盯着终端。在此之前它们只写进日志和
Prometheus 计数器,等于"发生了但没人知道"。

**设计上刻意保持极简:一个 webhook POST,没有重试队列、没有模板引擎、
没有分级路由。** 这一层的失败绝不能影响交易——通知发不出去最多是少收到
一条消息,而为了"保证送达"引入的队列/重试反而会带来新的故障面。所有
异常在这里就地吞掉并记日志,永不向上抛。

同时支持两种目标,按配置里填了哪个决定:

- **Telegram**:填 `NOTIFY_TELEGRAM_BOT_TOKEN` + `NOTIFY_TELEGRAM_CHAT_ID`。
  自用场景最省事的一种——手机上直接收推送,不需要自建任何东西。
- **通用 webhook**:填 `NOTIFY_WEBHOOK_URL`。POST 一个
  `{"level":..., "title":..., "body":...}` 的 JSON,接什么由你决定
  (Slack/Discord/飞书的 incoming webhook,或自己的服务)。

两个都填就都发;都不填就是关闭状态,`notify()` 直接返回,不产生任何开销。
"""

import asyncio
import logging
from enum import Enum

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

NOTIFY_TIMEOUT_SECONDS = 10.0
"""发通知的超时。短一点是刻意的——这条路径可能在下单/对账的关键流程里被
调用,不能因为通知目标挂了就把交易逻辑拖住。"""


class NotifyLevel(str, Enum):
    """通知级别。只有三档,不做更细的分级——分级越细,"这条该用哪一档"
    就越容易变成每个调用点各自纠结的问题,而收件人真正在意的只有
    "要不要现在放下手里的事去看"。"""

    INFO = "info"
    """例行状态,知道就好。"""

    WARNING = "warning"
    """出了问题但系统已经自己处理了(比如熔断已触发、账户已停止交易)。"""

    CRITICAL = "critical"
    """**需要人立刻介入,系统自己处理不了。** 目前只有一种:
    `SUBMISSION_UNKNOWN`——可能已经在交易所成立了一笔我们不确定的订单,
    只能靠人去交易所核对。"""


_EMOJI = {NotifyLevel.INFO: "ℹ️", NotifyLevel.WARNING: "⚠️", NotifyLevel.CRITICAL: "🚨"}


async def notify(
    level: NotifyLevel, title: str, body: str = "", *, settings: Settings | None = None
) -> None:
    """发一条通知。**永不抛异常** —— 见模块文档字符串。

    没有配置任何通知目标时直接返回,不发起任何网络请求。
    """
    resolved = settings if settings is not None else get_settings()
    targets = []
    if resolved.notify_telegram_bot_token and resolved.notify_telegram_chat_id:
        targets.append(_send_telegram(resolved, level, title, body))
    if resolved.notify_webhook_url:
        targets.append(_send_webhook(resolved, level, title, body))
    if not targets:
        return

    # 两个目标互不影响:一个挂了不该让另一个也收不到。
    # `return_exceptions=True` 保证 gather 本身不抛。
    results = await asyncio.gather(*targets, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            logger.warning("发送通知失败: %s", result, extra={"event": "notify_failed"})


async def _send_telegram(
    settings: Settings, level: NotifyLevel, title: str, body: str
) -> None:
    text = f"{_EMOJI[level]} *{title}*"
    if body:
        text += f"\n\n{body}"
    async with httpx.AsyncClient(timeout=NOTIFY_TIMEOUT_SECONDS) as client:
        response = await client.post(
            f"https://api.telegram.org/bot{settings.notify_telegram_bot_token}/sendMessage",
            json={
                "chat_id": settings.notify_telegram_chat_id,
                "text": text,
                "parse_mode": "Markdown",
            },
        )
        response.raise_for_status()


async def _send_webhook(
    settings: Settings, level: NotifyLevel, title: str, body: str
) -> None:
    async with httpx.AsyncClient(timeout=NOTIFY_TIMEOUT_SECONDS) as client:
        response = await client.post(
            str(settings.notify_webhook_url),
            json={"level": level.value, "title": title, "body": body},
        )
        response.raise_for_status()
