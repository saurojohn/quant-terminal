"""内置轮动策略注册表(Task 21)。

回测 API 收到的是"字符串 key + 参数字典",引擎要的是一个已配置好的
`RotationStrategy` 实例——这层翻译就是本模块存在的全部意义。

`params_schema()` 的输出还落库到 `Strategy.params_schema`(Task 22 前端据此
动态生成参数表单),所以字段描述要写得让不熟悉代码的人也能看懂在配什么。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException
from typing import Any, cast

from app.strategies.examples import (
    BreakoutMomentum,
    FundingCarry,
    LowVolatility,
    MeanReversion,
    MomentumRotation,
    TrendFilteredMomentum,
    VolatilityAdjustedMomentum,
)
from app.strategies.rotation import RotationStrategy
from app.strategies.schedule import period_to_timedelta
from app.strategies.weighting import Weighting


class UnknownStrategyError(ValueError):
    """请求了注册表里不存在的策略 key。"""


class InvalidStrategyParamsError(ValueError):
    """参数名或参数值不合法。"""


@dataclass(frozen=True)
class ParamField:
    type: str
    """`"int" | "decimal" | "optional_bps" | "bool" | "weighting" | "period"`,
    决定校验与前端控件。

    `optional_bps` 与 `decimal` 的区别有两处,而且都不是小事:**允许留空**
    (表示这个功能不开)、**允许 0**(挂在标记价上是一个真实的选择)。拿
    `decimal` 凑合会把这两种合法输入都判成错。"""

    default: Any
    description: str


@dataclass(frozen=True)
class StrategyDescriptor:
    key: str
    display_name: str
    description: str
    cls: type[RotationStrategy]
    params: dict[str, ParamField] = field(default_factory=dict)


def _common_params(cls: type[RotationStrategy]) -> dict[str, ParamField]:
    return {
        "rebalance": ParamField(
            "period", cls.rebalance, "调仓周期,格式 <数字><m/h/d>(如 4h、1d),或 1w"
        ),
        "top_n": ParamField("int", cls.top_n, "做多(以及做空,若开启)的标的数"),
        "weighting": ParamField(
            "weighting", cls.weighting.value, "权重分配方案:等权/打分比例/逆波动率/风险平价"
        ),
        "leverage": ParamField(
            "decimal", str(cls.leverage), "目标组合杠杆——总敞口相对权益的倍数,不是保证金杠杆"
        ),
        "allow_short": ParamField("bool", cls.allow_short, "是否同时做空打分最低的 top_n 个标的"),
        "maker_offset_bps": ParamField(
            "optional_bps",
            "" if cls.maker_offset_bps is None else str(cls.maker_offset_bps),
            "挂单调仓偏移(基点),留空 = 市价单。挂 post-only 限价单省下 taker/maker 费差,"
            "代价是可能不成交。回测里还要把「挂单可挂几根 bar」设成大于 0 才会有成交",
        ),
    }


REGISTRY: dict[str, StrategyDescriptor] = {
    "momentum_rotation": StrategyDescriptor(
        key="momentum_rotation",
        display_name="动量轮动",
        description="按过去 N 根 bar 的累计收益打分,做多最强的几个。",
        cls=MomentumRotation,
        params={
            **_common_params(MomentumRotation),
            "lookback": ParamField("int", MomentumRotation.lookback, "打分所需的历史 bar 数"),
        },
    ),
    "trend_filtered_momentum": StrategyDescriptor(
        key="trend_filtered_momentum",
        display_name="趋势过滤动量",
        description=(
            "动量轮动,但只在标的自己的高周期趋势向上时才给分——"
            "小周期挑入场,大周期定方向。"
        ),
        cls=TrendFilteredMomentum,
        params={
            **_common_params(TrendFilteredMomentum),
            "lookback": ParamField("int", TrendFilteredMomentum.lookback, "打分所需的历史 bar 数"),
            "trend_period": ParamField(
                "period", TrendFilteredMomentum.trend_period,
                "趋势过滤所用的高周期(如 4h、1d);应当大于回测的 K 线周期",
            ),
            "trend_lookback": ParamField(
                "int", TrendFilteredMomentum.trend_lookback, "高周期上取几根算均线"
            ),
        },
    ),
    "volatility_adjusted_momentum": StrategyDescriptor(
        key="volatility_adjusted_momentum",
        display_name="波动率调整动量",
        description="用收益/波动率打分,按风险平价分配权重。",
        cls=VolatilityAdjustedMomentum,
        params={
            **_common_params(VolatilityAdjustedMomentum),
            "lookback": ParamField(
                "int", VolatilityAdjustedMomentum.lookback, "打分与协方差估计所需的历史 bar 数"
            ),
        },
    ),
    "funding_carry": StrategyDescriptor(
        key="funding_carry",
        display_name="资金费率套利(裸腿)",
        description=(
            "做多资金费率最负的合约,收取多头方向的资金费。"
            "⚠️ 未对冲价格风险,极端费率往往伴随单边行情。"
        ),
        cls=FundingCarry,
        params=_common_params(FundingCarry),
    ),
    # 实盘 Phase 5 扩充。前三个策略全是动量方向的变体,缺少两类对照:
    # 反向效应(均值回归)和朴素基准(低波动)。有了它们,"我这个复杂策略
    # 到底有没有价值"才是一个能被回测回答的问题,而不是只能自己跟自己比。
    "mean_reversion": StrategyDescriptor(
        key="mean_reversion",
        display_name="短期均值回归",
        description=(
            "做多跌得最狠的几个,赌短期反弹。与动量轮动方向相反,"
            "是检验当前市场到底是动量还是反转生效的对照组。"
        ),
        cls=MeanReversion,
        params={
            **_common_params(MeanReversion),
            "lookback": ParamField(
                "int", MeanReversion.lookback,
                "打分窗口。取短(默认 24 根)——窗口一长就变成反向动量,那是另一回事",
            ),
        },
    ),
    "low_volatility": StrategyDescriptor(
        key="low_volatility",
        display_name="低波动",
        description=(
            "做多波动率最低的几个(低波动异象)。"
            "同时是一个有用的朴素基准:复杂策略跑不赢它就说明复杂度没产生价值。"
        ),
        cls=LowVolatility,
        params={
            **_common_params(LowVolatility),
            "lookback": ParamField("int", LowVolatility.lookback, "波动率估计所需的历史 bar 数"),
        },
    ),
    "breakout_momentum": StrategyDescriptor(
        key="breakout_momentum",
        display_name="突破动量",
        description=(
            "做多离区间高点最近的几个。与动量轮动的区别是看形状不看幅度——"
            "天然排除冲高回落的标的。"
        ),
        cls=BreakoutMomentum,
        params={
            **_common_params(BreakoutMomentum),
            "lookback": ParamField("int", BreakoutMomentum.lookback, "区间高点的回看窗口"),
        },
    ),
}


def list_strategies() -> list[StrategyDescriptor]:
    return [REGISTRY[key] for key in sorted(REGISTRY)]


def _get(key: str) -> StrategyDescriptor:
    descriptor = REGISTRY.get(key)
    if descriptor is None:
        raise UnknownStrategyError(f"未知策略 {key!r},可选:{', '.join(sorted(REGISTRY))}")
    return descriptor


def params_schema(key: str) -> dict[str, Any]:
    descriptor = _get(key)
    return {
        name: {"type": f.type, "default": f.default, "description": f.description}
        for name, f in descriptor.params.items()
    }


def build_strategy(key: str, params: Mapping[str, Any]) -> RotationStrategy:
    """按 key 构造策略实例,并用 `params` 覆盖声明式参数。

    **必须在构造前把覆盖值定成类属性,再实例化**——不能"先 `cls()` 再逐个
    赋值给实例"。`RotationStrategy.__init__` 在构造那一刻就用 `self.rebalance`
    建好了 `RebalanceSchedule`;构造后再改实例的 `rebalance`,调度器用的
    还是旧值,配置看起来生效、实际没生效,是本项目反复出现过的那类坑
    (Task 19 的 `_schedule` 就是因为这个原因不能是类属性)。
    """
    descriptor = _get(key)
    unknown = set(params) - set(descriptor.params)
    if unknown:
        raise InvalidStrategyParamsError(
            f"{key} 不支持这些参数:{', '.join(sorted(unknown))}"
        )

    overrides = {
        name: _coerce(name, descriptor.params[name].type, value)
        for name, value in params.items()
    }
    if not overrides:
        return descriptor.cls()

    configured = cast(
        "type[RotationStrategy]",
        type(f"{descriptor.cls.__name__}Configured", (descriptor.cls,), overrides),
    )
    return configured()


def _coerce(name: str, type_name: str, value: Any) -> Any:
    try:
        if type_name == "int":
            coerced_int = int(value)
            if coerced_int <= 0:
                raise ValueError("必须为正整数")
            return coerced_int
        if type_name == "decimal":
            coerced_decimal = Decimal(str(value))
            if coerced_decimal <= 0:
                raise ValueError("必须为正数")
            return coerced_decimal
        if type_name == "optional_bps":
            # 留空 = 不开这个功能。**不能写成 0**——0 表示"挂在标记价上",
            # 是最激进的挂单位置,与"走市价单"完全是两回事。
            if value is None or str(value).strip() == "":
                return None
            coerced_bps = Decimal(str(value))
            if coerced_bps < 0 or coerced_bps > 1000:
                # 上界挡的是单位搞错:想写「0.05%」却写成 5000 的话,单会挂到
                # 50% 之外、永远不会成交——那是静默地什么都不做。
                raise ValueError("必须在 0 到 1000 基点之间,留空表示走市价单")
            return coerced_bps
        if type_name == "bool":
            if not isinstance(value, bool):
                raise ValueError("必须为布尔值")
            return value
        if type_name == "weighting":
            return Weighting(value)
        if type_name == "period":
            text = str(value)
            if text != "1w":
                period_to_timedelta(text)  # 只借用它的校验,格式不对会抛 ValueError
            return text
    except (ValueError, DecimalException) as exc:
        raise InvalidStrategyParamsError(f"参数 {name!r} 的值 {value!r} 不合法:{exc}") from exc
    raise AssertionError(f"未知的参数类型 {type_name!r}(注册表定义有误)")
