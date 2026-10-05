import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchBacktest } from "../api/client";
import type { Kline } from "../market/types";
import type { EquityPointOut } from "./types";
import { AttributionChart } from "./AttributionChart";
import {
  BENCHMARK_KINDS,
  benchmarkEquityCurve,
  equalWeightEquityCurve,
  fetchBenchmarkKlines,
  type BenchmarkKind,
} from "./benchmark";
import { curveMetrics } from "./curveMetrics";
import { EquityChart } from "./EquityChart";
import { FillsTable } from "./FillsTable";
import { PerformanceCards } from "./PerformanceCards";
import { RebalanceTable } from "./RebalanceTable";
import { simulatedPeriod } from "./resultData";
import "./BacktestResults.css";

function day(ts: string): string {
  return ts.slice(0, 10);
}

/** 结果页顶部的区间行。
 *
 * **显示的是真正模拟过的区间,不是请求的区间。** 此前这一页根本不显示任何
 * 区间,而库里的 K 线历史往往比合约上市时间短得多——一个请求 2024-01-01 起
 * 的回测,权益曲线可能从 2025-06-15 才开始,而总收益/年化/夏普全是按后者
 * 算的。不显示区间时,读的人只能拿自己填过的那个日期去理解这几个数字。
 */
function PeriodLine({
  points,
  requested,
}: {
  points: EquityPointOut[];
  requested: { start: string; end: string };
}) {
  const period = simulatedPeriod(points, requested.start);
  if (period === null) return null;
  return (
    <p className="backtest-results-period" data-testid="backtest-period">
      区间 {day(period.actualStart)} → {day(period.actualEnd)}
      {period.differs && (
        <span className="backtest-results-period-gap">
          {" "}
          —— 你请求的是 {day(requested.start)} 起,但最早的数据在
          {" "}
          {day(period.actualStart)};<strong>前 {Math.round(period.missingHeadDays)}
          {" "}天没有数据,没有被回测过</strong>。下面所有指标都是按实际跑过的这一段算的。
        </span>
      )}
    </p>
  );
}

function paramString(params: Record<string, unknown>, key: string, fallback: string): string {
  const value = params[key];
  return typeof value === "string" ? value : fallback;
}

/** 单次回测的完整结果视图:绩效卡片、盈亏归因、权益曲线(含基准/回撤/
 * 杠杆时序)、调仓明细、成交明细——Task 22 描述里列的六样东西都在这里。
 */
export function BacktestResults({ runId, onBack }: { runId: number; onBack?: () => void }) {
  // **默认仍是「持有 BTC」**,与这个选择器加入之前一致。
  const [benchmarkKind, setBenchmarkKind] = useState<BenchmarkKind>("btc");
  const query = useQuery({
    queryKey: ["backtest", runId],
    queryFn: () => fetchBacktest(runId),
  });

  // 与 `EquityChart` 用同一个 queryKey —— React Query 去重并共用缓存,
  // 不会因为多显示几个基准数字就再拉一遍几千根 K 线。
  const points = query.data?.result?.equity_curve.points;
  const start = points?.[0]?.ts;
  const end = points?.[points.length - 1]?.ts;
  const exchange = paramString(query.data?.params ?? {}, "exchange", "gateio");
  const interval = paramString(query.data?.params ?? {}, "interval", "1h");

  const symbols = (query.data?.params.symbols as string[] | undefined) ?? [];

  const benchmarkQuery = useQuery({
    queryKey: ["benchmark", exchange, interval, start, end, benchmarkKind, symbols.length],
    enabled: start !== undefined && end !== undefined,
    queryFn: async () => {
      if (benchmarkKind === "btc") {
        const { klines } = await fetchBenchmarkKlines(
          exchange, interval, start as string, end as string);
        return { kind: "btc" as const, klines };
      }
      // **必须分页取,不能一发 limit=5000 了事。** `load_klines(limit=…)`
      // 取的是**最新**的那 5000 根(后端文档字符串写着"从最新的一端往回取"),
      // 于是一条 10,256 个点的权益曲线只会拿到后半段——实测正是这个把等权
      // 基准整个打成了空。`fetchBenchmarkKlines` 本来就是为这件事写的。
      const bySymbol = new Map<string, Kline[]>();
      for (const symbol of symbols) {
        const { klines } = await fetchBenchmarkKlines(
          exchange, interval, start as string, end as string, symbol);
        bySymbol.set(symbol, klines);
      }
      return { kind: "equal_weight" as const, bySymbol };
    },
  });

  const benchmarkMetrics = useMemo(() => {
    const data = benchmarkQuery.data;
    if (points === undefined || data === undefined) return null;
    const capital = Number(query.data?.initial_capital ?? 0);
    const curve =
      data.kind === "btc"
        ? benchmarkEquityCurve(points, data.klines, capital)
        : equalWeightEquityCurve(points, data.bySymbol, capital);
    if (curve.length === 0) return null;
    return curveMetrics(curve);
  }, [points, benchmarkQuery.data, query.data?.initial_capital]);

  if (query.isLoading) {
    return <p className="backtest-results-status">正在加载回测结果…</p>;
  }
  if (query.isError || query.data === undefined) {
    return <p className="backtest-results-status backtest-results-status--error">无法加载回测结果</p>;
  }

  const run = query.data;

  return (
    <div className="backtest-results">
      <div className="backtest-results-header">
        <h2>回测 #{run.id}</h2>
        {onBack && (
          <button type="button" onClick={onBack}>
            ← 返回
          </button>
        )}
      </div>

      {run.result && <PeriodLine points={run.result.equity_curve.points} requested={run} />}

      {run.status !== "completed" && (
        <p className="backtest-results-status">
          状态:{run.status}
          {run.status !== "failed" && <> ({run.progress_pct}%)</>}
        </p>
      )}
      {run.status === "failed" && <pre className="backtest-results-error">{run.error}</pre>}

      {run.result && (
        <>
          <section>
            <h3>绩效指标</h3>
            {/* 复用 `EquityChart` 那条查询的同一个 queryKey —— React Query
                会去重并共用缓存,不会因为多显示几个基准数字而再拉一遍
                几千根 K 线。 */}
            <label className="backtest-results-benchmark">
              基准
              <select
                aria-label="基准"
                value={benchmarkKind}
                onChange={(e) => setBenchmarkKind(e.target.value as BenchmarkKind)}
              >
                {BENCHMARK_KINDS.map((b) => (
                  <option key={b.kind} value={b.kind}>
                    {b.label}
                  </option>
                ))}
              </select>
              {/* 对选股/轮动策略,「等权持有标的池」才是对的基准——它把
                  "挑标的"这件事单独摘出来。 */}
              <span className="backtest-results-benchmark-hint">
                {BENCHMARK_KINDS.find((b) => b.kind === benchmarkKind)?.hint}
              </span>
            </label>
            <PerformanceCards
              report={run.result.metrics}
              benchmark={benchmarkMetrics}
              benchmarkLabel={
                BENCHMARK_KINDS.find((b) => b.kind === benchmarkKind)?.label ?? "基准"
              }
            />
          </section>

          {run.result.metrics.attribution && (
            <section>
              <h3>盈亏归因</h3>
              <AttributionChart attribution={run.result.metrics.attribution} />
            </section>
          )}

          <section>
            <h3>权益曲线 / 回撤 / 杠杆时序</h3>
            <EquityChart
              exchange={paramString(run.params, "exchange", "gateio")}
              interval={paramString(run.params, "interval", "1h")}
              initialCapital={Number(run.initial_capital)}
              points={run.result.equity_curve.points}
            />
          </section>

          <section>
            <h3>调仓明细</h3>
            <RebalanceTable rebalances={run.result.rebalances} />
          </section>

          <section>
            <h3>成交明细</h3>
            <FillsTable fills={run.result.fills} />
          </section>
        </>
      )}
    </div>
  );
}
