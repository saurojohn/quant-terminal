"""把回测结果的领域对象转成 JSON 可序列化的字典(Task 21)。

只做纯粹的数据搬运——`Decimal` → 字符串(与 `app/schemas/market.py` 的
理由相同:经 float 中间态转字符串会引入原本不存在的误差)、`timedelta` →
秒数、tuple → dict。放在 `app.backtest` 而不是 API 层,是因为转换的是
`app.backtest`/`app.engine` 的领域对象,和它们属于同一层关注点——API 层
只管把这里产出的字典塞进响应模型或直接落库到 JSONB 列。
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from app.backtest.engine import EquitySnapshot, Fill
from app.backtest.metrics import Attribution, Drawdown, PerformanceReport
from app.backtest.rebalancer import RebalancePlan


def _dec(value: Decimal) -> str:
    return str(value)


def _opt_dec(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def serialize_report(report: PerformanceReport) -> dict[str, Any]:
    return {
        "initial_equity": _dec(report.initial_equity),
        "final_equity": _dec(report.final_equity),
        "total_return": _dec(report.total_return),
        "annualized_return": _dec(report.annualized_return),
        "sharpe": _opt_dec(report.sharpe),
        "sortino": _opt_dec(report.sortino),
        "drawdown": _serialize_drawdown(report.drawdown),
        "calmar": _opt_dec(report.calmar),
        "win_rate": _opt_dec(report.win_rate),
        "profit_factor": _opt_dec(report.profit_factor),
        "turnover": _dec(report.turnover),
        "funding_paid": _dec(report.funding_paid),
        "funding_received": _dec(report.funding_received),
        "total_fees": _dec(report.total_fees),
        "liquidation_count": report.liquidation_count,
        "liquidation_loss": _dec(report.liquidation_loss),
        "max_margin_usage": _dec(report.max_margin_usage),
        "leverage_series": [
            {"symbol": symbol, "leverage": leverage, "runs": length}
            for symbol, leverage, length in report.leverage_series
        ],
        "attribution": (
            _serialize_attribution(report.attribution) if report.attribution else None
        ),
        "sample_size": report.sample_size,
        "degradations": list(report.degradations),
    }


def _serialize_drawdown(dd: Drawdown) -> dict[str, Any]:
    return {
        "max_drawdown": _dec(dd.max_drawdown),
        "peak_index": dd.peak_index,
        "trough_index": dd.trough_index,
        "duration_seconds": dd.duration.total_seconds(),
    }


def _serialize_attribution(a: Attribution) -> dict[str, Any]:
    return {
        "price_pnl": _dec(a.price_pnl),
        "fees": _dec(a.fees),
        "funding_cost": _dec(a.funding_cost),
        "liquidation_loss": _dec(a.liquidation_loss),
        "wallet_change": _dec(a.wallet_change),
        "residual": _dec(a.residual),
    }


def serialize_equity_curve(curve: list[EquitySnapshot]) -> dict[str, Any]:
    return {
        "points": [
            {
                "ts": snapshot.ts.isoformat(),
                "equity": _dec(snapshot.equity),
                "wallet_balance": _dec(snapshot.wallet_balance),
                "used_margin": _dec(snapshot.used_margin),
                "gross_exposure": _dec(snapshot.gross_exposure),
                "leverage": dict(snapshot.leverage),
            }
            for snapshot in curve
        ]
    }


def serialize_fills(fills: list[Fill]) -> list[dict[str, Any]]:
    return [
        {
            "ts": fill.ts.isoformat(),
            "symbol": fill.symbol,
            "qty": _dec(fill.qty),
            "price": _dec(fill.price),
            "fee": _dec(fill.fee),
            "realized_pnl": _dec(fill.realized_pnl),
            "is_maker": fill.is_maker,
        }
        for fill in fills
    ]


def serialize_rebalances(
    plans: list[tuple[datetime, RebalancePlan]],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for ts, plan in plans:
        symbols = sorted(set(plan.target_weights) | set(plan.achieved_weights))
        result.append(
            {
                "ts": ts.isoformat(),
                "target_weights": {s: _dec(w) for s, w in plan.target_weights.items()},
                "achieved_weights": {s: _dec(w) for s, w in plan.achieved_weights.items()},
                "deviation": {s: _dec(plan.deviation(s)) for s in symbols},
                "skipped": [
                    {
                        "symbol": skipped.symbol,
                        "reason": skipped.reason,
                        "target_weight": _dec(skipped.target_weight),
                        "achieved_weight": _dec(skipped.achieved_weight),
                    }
                    for skipped in plan.skipped
                ],
                "scaled_down": _opt_dec(plan.scaled_down),
                "orders": [
                    {"symbol": order.symbol, "side": order.side.value, "qty": _dec(order.qty)}
                    for order in plan.orders
                ],
            }
        )
    return result
