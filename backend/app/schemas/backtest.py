"""回测任务 API 的请求/响应模型(Task 21)。

`Decimal` 保持 pydantic 默认的字符串序列化——与 `app/schemas/market.py`
同样的理由:经 float 中间态会引入原本不存在的误差。
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from app.exchanges.retention import INTERVAL_SECONDS
from app.models.strategy import BacktestStatus
from app.services.sweep_grid import MAX_SWEEP_WINDOWS


class FeeConfigIn(BaseModel):
    """**没有默认值不是疏漏。** 手续费是交易所与账户等级特有的,内核和
    这层 API 都不该替用户猜一个数字——猜错了看起来跑通了,结果却是错的。
    """

    maker_fee: Decimal
    taker_fee: Decimal
    liquidation_fee_rate: Decimal = Field(
        default=Decimal(0),
        description=(
            "强平价公式里预留的平仓手续费率,默认 0(不预留)。"
            "Gate.io 官方文档(2025-08-19 版《Estimated Liquidation Price and "
            "Bankruptcy Price Calculations》,逐仓公式 Est. Liq. Price = "
            "(Entry ± Margin/ContractMultiplier/Amount) / [1 ± (MMR + Taker Fee Rate)]，"
            "官方算例用的正是 0.00075)已实测确认 Gate.io 的强平价**预留**该项——"
            "要对齐 Gate.io 真实强平价,请把这个字段设成合约的 taker 基准费率"
            "(BTC/USDT:USDT 实测为 0.00075)。Binance 官方公式没有这一项，"
            "对齐 Binance 时留 0 即可。"
        ),
    )


class SlippageConfigIn(BaseModel):
    bps: Decimal = Decimal(0)
    """与订单大小无关的固定滑点。"""

    impact_bps_at_full_bar: Decimal = Field(default=Decimal(0), ge=0, le=100_000)
    """冲击成本系数。**0(默认)= 关闭,与这个字段加入之前逐字节等价。**

    含义是"一笔吃掉整根 bar 全部成交额的单要付多少 bps",实际冲击按
    `系数 × sqrt(参与率)` 缩放,参与率用该标的**此前**若干根 bar 的成交额
    中位数作分母。

    **为什么需要它**:本项目库里 1h `quote_volume` 的中位数,BTC 是 2.57 亿
    美元,AKE 是 8000 美元——差五个数量级。同一笔一万美元的单在前者是一根
    bar 的 0.004%、在后者是 125%,固定 bps 对两者收同样的滑点,等于假装
    小票也能按理想价成交。选股类策略最容易撞上这件事,因为它们本来就会
    把资金往冷门标的上放。
    """

    fill_requires_trade_through: bool = False
    """挂单要**穿过**挂单价才算成交(默认 `False` = 触及即成交,与这个字段
    加入之前完全一样)。

    关着时,一根 bar 的最低价恰好等于买单价就算成交——等于假设你排在那个
    价位队列的最前面且没有竞争者。开着更接近现实,但会改变**所有**用到挂单
    的回测结果,所以是显式选项而不是新默认;关着的时候结果页的降级记录里
    会带一条注脚。
    """

    limit_resting_bars: int = Field(default=0, ge=0, le=100)
    """限价单最多挂住几根 bar 等成交。**默认 0 = 不成交即撤。**

    放在滑点配置里而不是另开一段:它和 `bps` 是同一类东西——都是"执行环境
    长什么样"的描述,而不是策略的决定。策略决定挂多远(`maker_offset_bps`),
    执行环境决定挂多久。

    **挂单调仓必须把它设成大于 0,否则回测会显示"从来没交易过"**:限价单在
    下一根开盘价上不能立即成交就被撤掉了。上界 100 根:挂了上百根 bar 才成交
    的单,成交时的决策依据早已失效,那种成交比不成交更有害。
    """


class BacktestCreate(BaseModel):
    strategy_key: str = Field(description="策略注册表 key,取值见 GET /api/strategies")
    strategy_params: dict[str, Any] = Field(default_factory=dict)

    exchange: str
    symbols: list[str] = Field(min_length=1, max_length=2000)
    interval: str = "1h"

    start: datetime
    end: datetime
    initial_capital: Decimal

    leverage: int = Field(default=1, gt=0, description="新开仓位的保证金杠杆倍数")

    fee_config: FeeConfigIn
    slippage_config: SlippageConfigIn = Field(default_factory=SlippageConfigIn)

    @field_validator("initial_capital")
    @classmethod
    def _positive_capital(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("initial_capital 必须为正")
        return value

    @field_validator("interval")
    @classmethod
    def _known_interval(cls, value: str) -> str:
        if value not in INTERVAL_SECONDS:
            raise ValueError(f"未知周期 {value!r},可选:{', '.join(sorted(INTERVAL_SECONDS))}")
        return value

    @model_validator(mode="after")
    def _end_after_start(self) -> "BacktestCreate":
        if self.end <= self.start:
            raise ValueError("end 必须晚于 start")
        return self


class BacktestSummaryOut(BaseModel):
    id: int
    status: BacktestStatus
    progress_pct: int
    strategy_id: int
    universe_id: int
    start: datetime
    end: datetime
    initial_capital: Decimal
    created_at: datetime
    finished_at: datetime | None
    error: str | None


class BacktestDetailOut(BacktestSummaryOut):
    params: dict[str, Any]
    fee_config: dict[str, Any]
    slippage_config: dict[str, Any]
    result: dict[str, Any] | None = None


class StrategyOut(BaseModel):
    key: str
    display_name: str
    description: str
    params_schema: dict[str, Any]


# ----------------------------------------------------------------------
# 参数扫描(功能 #5)
# ----------------------------------------------------------------------


class SweepCreate(BacktestCreate):
    """扫描请求 = 一份普通回测配置 + 一张参数网格。

    继承 `BacktestCreate` 是有意的:除了被扫的那几个参数,一次扫描的其余
    配置(时间区间、标的、手续费、滑点)必须完全一致,否则各格之间的差异
    就不只来自参数了,这张表也就失去了意义。`strategy_params` 在这里的角色
    是**没被扫的参数的固定值**,网格里的键会覆盖它。
    """

    name: str = Field(min_length=1, max_length=128, description="给这次扫描起的名字")
    grid: dict[str, list[Any]] = Field(
        min_length=1,
        max_length=8,
        description="{策略参数名: [取值...]},展开成笛卡尔积。组合数上限见 MAX_SWEEP_POINTS",
    )

    cost_grid: dict[str, list[Any]] = Field(
        default_factory=dict,
        max_length=4,
        description=(
            "{成本轴: [取值...]},与 `grid` 做笛卡尔积。可扫的轴见 "
            "`app/services/sweep_grid.py::COST_AXES`(滑点 bps、冲击成本系数、"
            "maker/taker 费率)。默认空 = 全部网格点共用同一份成本配置,"
            "与这个字段加入之前完全一样。"
        ),
    )
    """**"5bp 变 20bp,结论会不会翻转"此前只能手建 N 个回测去问。**

    真实滑点是这个系统里唯一一个用户自己也不确定的输入(`FeeConfigIn` 拒绝
    给默认值就是这个理由,`tasks/todo.md` 里"滑点 bps 取值"至今是一处留白)。
    既然这个数注定不确定,研究流程里就该有一步是"在一段区间上都试一遍,
    看结论在哪一档翻转"。高换手策略的夏普对成本几乎是线性衰减的。
    """

    window_count: int = Field(
        default=1,
        ge=1,
        le=MAX_SWEEP_WINDOWS,
        description=(
            "把 `[start, end]` 等分成几段互不重叠的样本外窗口,每段单独跑一次。"
            "默认 1 = 整段跑一次,与这个字段加入之前完全一样。"
        ),
    )
    """**"这条曲线是真的稳,还是某一段行情替它扛了"** —— 单次回测答不了这句。

    参数扫描给的是"哪组参数最好",而最好的那一组恰恰最可能是被过拟合出来的:
    在一整段历史上挑冠军,挑中的往往是最会背这段历史的那一个。切成若干段各跑
    一次之后,问题就从"最高的夏普是多少"变成"**最差的那一段是多少**"——后者
    才是没见过的行情里能指望的下限。

    所以这个轴和 `grid`/`cost_grid` 有个本质区别:那两张网格的格点是**候选项**
    (挑最好的一个用),窗口不是。**按夏普给窗口排序、取第一名,是这个功能唯一
    真正的误用方式**,前端因此不给窗口列排序,只给逐参数组合的最差窗口与离散度。
    """

    @field_validator("grid", "cost_grid")
    @classmethod
    def _bounded_axes(cls, value: dict[str, list[Any]]) -> dict[str, list[Any]]:
        # 单轴取值数也要设上限:组合总数的检查在 `expand_grid` 里,但那要先
        # 把列表读进来——一个带十万个元素的轴在到达那里之前就该被挡掉。
        for name, values in value.items():
            if not values:
                raise ValueError(f"参数 {name!r} 没有给出任何取值")
            if len(values) > 32:
                raise ValueError(f"参数 {name!r} 的取值超过 32 个")
        return value


class SweepPointOut(BaseModel):
    """网格里的一格。"""

    run_id: int
    status: BacktestStatus
    progress_pct: int

    start: datetime
    end: datetime
    """这一格实际跑的区间。**多窗口扫描里每格各不相同**,前端要靠它把同一段
    区间的基准收益算出来并排显示——"这组参数在这一段跑赢基准了吗"才是 alpha
    的问题,而"这一段是不是正收益"多半只是在问行情涨没涨。

    单窗口扫描里所有格点的区间都一样,这两个字段就是那份配置本身,不占额外
    含义。**用 run 自己的区间,不解析窗口标签**:标签是给人看的显示文本,
    拿它做计算是在给自己埋一颗以后改文案就炸的雷。
    """

    params: dict[str, Any] = Field(description="这一格被扫参数的取值,只含网格里的键")
    metrics: dict[str, Any] | None = Field(
        default=None, description="跑完才有;失败/进行中为 null"
    )
    error: str | None = None


class SweepSummaryOut(BaseModel):
    id: int
    name: str
    strategy_key: str
    grid: dict[str, list[Any]]
    created_at: datetime
    total_points: int
    completed_points: int
    failed_points: int


class SweepDetailOut(SweepSummaryOut):
    points: list[SweepPointOut]
