import { useQuery } from "@tanstack/react-query";
import { fetchBacktest } from "../api/client";
import { AttributionChart } from "./AttributionChart";
import { EquityChart } from "./EquityChart";
import { FillsTable } from "./FillsTable";
import { PerformanceCards } from "./PerformanceCards";
import { RebalanceTable } from "./RebalanceTable";
import "./BacktestResults.css";

function paramString(params: Record<string, unknown>, key: string, fallback: string): string {
  const value = params[key];
  return typeof value === "string" ? value : fallback;
}

/** 单次回测的完整结果视图:绩效卡片、盈亏归因、权益曲线(含基准/回撤/
 * 杠杆时序)、调仓明细、成交明细——Task 22 描述里列的六样东西都在这里。
 */
export function BacktestResults({ runId, onBack }: { runId: number; onBack?: () => void }) {
  const query = useQuery({
    queryKey: ["backtest", runId],
    queryFn: () => fetchBacktest(runId),
  });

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
            <PerformanceCards report={run.result.metrics} />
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
