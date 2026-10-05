"""Prometheus 指标定义(实盘 Phase 5)。

**指标的选取标准是"实盘出问题时我需要知道什么",不是"能采集什么"。**
接实盘之前,系统里唯一的运行时可见性是日志——想回答"最近一小时下了多少
单、失败率多少、对账修正了几笔、有几个账户熔断了"这类问题,只能人肉翻
`logger.exception` 的文本。这在模拟盘阶段勉强能忍,接了真实资金之后不行:
`SUBMISSION_UNKNOWN`(提交结果不确定、明确需要人工核实)这种状态如果没有
告警通道,发现它的方式就只剩"某天想起来去翻日志"。

**刻意不做的事:**
- 不采集延迟直方图之类的通用 APM 指标。那套东西的价值在于优化性能,而这个
  系统的瓶颈从来不是自己的代码,是交易所的 API 限速。
- 不给指标打 `symbol` 标签。合约数量是几百量级(Gate.io 实测 889 个线性
  永续),按合约展开会让时间序列基数爆炸,而"哪个合约出问题"这个问题
  用日志查更合适——指标要回答的是"整体健康度",不是逐笔溯源。
- `account_id` 只打在与真实资金直接相关的指标上(下单/熔断),不是所有
  指标都打:账户数量可控(个位数到几十),这个基数是可以接受的,而
  "是哪个账户在出问题"恰恰是实盘运维第一个要问的问题。
"""

import logging

from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest

logger = logging.getLogger(__name__)

REGISTRY = CollectorRegistry()
"""自建 registry 而不是用 `prometheus_client` 的全局默认 registry——
默认 registry 是进程级全局单例,测试里重复导入模块会撞上"指标已注册"的
`ValueError`,而且 arq worker / live_fill_listener / backend 三个进程各自
导入这个模块时,用独立 registry 语义更清楚。"""

live_orders_submitted = Counter(
    "qt_live_orders_submitted_total",
    "提交给真实交易所的订单数(按账户与最终结果)",
    ["account_id", "outcome"],
    registry=REGISTRY,
)
"""`outcome` 取值:`accepted`(交易所受理)/`rejected`(业务性拒绝,如保证金
不足)/`submission_unknown`(网络超时导致提交结果不确定)。

**`submission_unknown` 是这个指标最重要的用途**——它意味着"可能已经在
交易所成立了一笔我们不确定的订单",是唯一一个"数值大于 0 就必须有人去看"
的状态。告警规则应当直接建在这个标签上,而不是等它体现在别的地方。"""

live_fills_recorded = Counter(
    "qt_live_fills_recorded_total",
    "落库的真实成交笔数(按账户与来源路径)",
    ["account_id", "source"],
    registry=REGISTRY,
)
"""`source` 取值:`websocket`(实时监听,主路径)/`reconciliation`(REST 对账
兜底)。

**两条路径的比例本身就是一个健康信号**:正常情况下绝大多数成交应该由
`websocket` 先看到,`reconciliation` 只捡漏。如果 `reconciliation` 的占比
持续走高,说明实时监听在悄悄失效——这个问题靠"进程还在不在"是看不出来的
(见 `app/services/live_health.py`)。"""

auto_trade_kill_switch_trips = Counter(
    "qt_auto_trade_kill_switch_trips_total",
    "自动调仓熔断触发次数(按账户与原因分类)",
    ["account_id", "reason"],
    registry=REGISTRY,
)
"""`reason` 是粗分类(`connection_unhealthy`/`tick_failed`),不是原始错误
文本——错误文本是无界的,当标签值会让基数失控;要看具体原因去查
`auto_trade_runs.error` 或日志。"""

live_position_drift = Counter(
    "qt_live_position_drift_total",
    "对账时发现本地成交流水累加的持仓与交易所不一致的次数(按账户)",
    ["account_id"],
    registry=REGISTRY,
)
"""**这个计数器持续增长意味着本地成交流水不完整。** 常见来源:交易所侧
强平、ADL 自动减仓、直接在交易所网页/App 上的手工交易——这些仓位变化都
不会经过本系统,因此不产生任何本地 `Fill` 行。

注意它**不表示下单会用错数据**(实盘持仓每次都实时查交易所),而是表示
盈亏归因/审计流水这条线上有缺口。详见 `app/worker.py::_check_position_drift`。"""

live_reconciliation_runs = Counter(
    "qt_live_reconciliation_runs_total",
    "对账 cron 的每账户执行结果",
    ["outcome"],
    registry=REGISTRY,
)
"""`outcome`:`ok`/`failed`。这条不打 `account_id`——对账 cron 是全系统
统一的维护任务,先关心的是"整体还在不在正常跑"。"""

live_ws_subscriptions = Gauge(
    "qt_live_ws_subscriptions",
    "当前正在上报存活的实盘 WebSocket 订阅数",
    registry=REGISTRY,
)
"""与 `qt_live_accounts_expected` 对比看:两者不相等就说明有账户的订阅没
建立起来。这正是"进程活着但零订阅"那个失效模式在指标上的形状。

**这两个 gauge 由 `GET /metrics` 在被抓取时现算,不是由 listener 进程写入。**
Counter 类指标(下单数/成交数)天生是每进程各自累加、由 Prometheus 按
`instance` 标签区分聚合的,没问题;但 gauge 表达的是"此刻的全局状态",
而 backend / worker / live-fill-listener 是三个独立进程,各有各的
`CollectorRegistry`——listener 进程往自己内存里写的 gauge,backend 进程的
`/metrics` 根本看不见,会一直吐 0。那不是"没有订阅",那是"这个进程不知道"
,是比没有指标更糟的谎。

好在这两个值完全可以从共享状态推出来:期望数 = 数据库里配了凭据的 LIVE
账户数,存活数 = Redis 里还没过期的心跳键数。因此改由抓取端现算(见
`refresh_live_subscription_gauges`),让指标说的是真话。"""

live_accounts_expected = Gauge(
    "qt_live_accounts_expected",
    "应当被监听的实盘账户数(已配置凭据的 LIVE 账户)",
    registry=REGISTRY,
)


async def refresh_live_subscription_gauges() -> None:
    """在 `/metrics` 被抓取时现算两个订阅相关的 gauge。

    见 `live_ws_subscriptions` 的文档字符串:gauge 表达"此刻的全局状态",
    而三个进程各有各的 registry,靠 listener 进程写入的话 backend 这边永远
    是 0——那是"这个进程不知道",不是"没有订阅"。两个值都能从共享状态推出来,
    所以在这里现算。

    **失败时不改动 gauge,让它保持上一次的值。** 数据库/Redis 抖一下不该让
    这两个数掉到 0 触发假告警;真的持续连不上,`/health` 那边已经在报 503 了,
    不需要这里再制造一份噪音。
    """
    # 局部导入:`app/observability` 是横切层,模块级依赖仓储/Redis 会让
    # 导入顺序变复杂(worker、listener 都要导入这个模块)。
    from app.db import get_sessionmaker
    from app.redis_client import get_redis
    from app.repositories.trading import TradingRepository
    from app.services.live_health import ws_subscription_is_alive

    try:
        async with get_sessionmaker()() as session:
            accounts = await TradingRepository(session).list_live_accounts_with_credentials()
            expected = [account.id for account in accounts]
        redis = get_redis()
        alive = 0
        for account_id in expected:
            if await ws_subscription_is_alive(redis, account_id):
                alive += 1
    except Exception:
        logger.exception("刷新实盘订阅 gauge 失败,保留上一次的值")
        return

    live_accounts_expected.set(len(expected))
    live_ws_subscriptions.set(alive)


def render_latest() -> bytes:
    """渲染成 Prometheus 文本格式。"""
    return generate_latest(REGISTRY)
