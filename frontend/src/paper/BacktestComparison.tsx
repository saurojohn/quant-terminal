import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchBacktestComparison, fetchBacktests } from "../api/client";
import type { CurveMetricsOut } from "./types";
import "./BacktestComparison.css";

/** 账户跑出来的曲线 vs 当初那份回测。
 *
 * **这是量化系统里最该被回答、也最容易被含糊过去的问题。** 回测说年化 40%、
 * 最大回撤 12%,跑了三周的账户实际是什么样?没有一个把两者摆在一起的地方,
 * 人只能凭印象说"感觉差不多"。
 *
 * 只显示按周期归一化、因而可比的三个指标。**总收益刻意不显示**:回测跑三年、
 * 账户跑三周,放在一起没有意义,而放上去的那一刻就会有人去比。
 */
function pct(value: string | null): string {
  if (value === null) return "—";
  return `${(Number(value) * 100).toFixed(2)}%`;
}

function num(value: string | null): string {
  return value === null ? "—" : Number(value).toFixed(2);
}

function interval(seconds: number): string {
  if (seconds >= 86400) return `${(seconds / 86400).toFixed(0)} 天`;
  if (seconds >= 3600) return `${(seconds / 3600).toFixed(0)} 小时`;
  return `${(seconds / 60).toFixed(0)} 分钟`;
}

/** 实盘减回测。夏普/年化是"越大越好",回撤是"越小越好"——配色不能一刀切。 */
function delta(live: string | null, backtest: string | null, higherIsBetter: boolean) {
  if (live === null || backtest === null) return null;
  const diff = Number(live) - Number(backtest);
  if (diff === 0) return { text: "持平", cls: undefined };
  const good = higherIsBetter ? diff > 0 : diff < 0;
  return { text: diff > 0 ? "高于回测" : "低于回测", cls: good ? "cmp-good" : "cmp-bad" };
}

function Row({
  label,
  live,
  backtest,
  format,
  higherIsBetter,
}: {
  label: string;
  live: string | null;
  backtest: string | null;
  format: (v: string | null) => string;
  higherIsBetter: boolean;
}) {
  const d = delta(live, backtest, higherIsBetter);
  return (
    <tr>
      <td className="cmp-label">{label}</td>
      <td>{format(backtest)}</td>
      <td>{format(live)}</td>
      <td className={d?.cls}>{d?.text ?? "—"}</td>
    </tr>
  );
}

function Sample({ metrics, label }: { metrics: CurveMetricsOut | null; label: string }) {
  if (metrics === null) return null;
  return (
    <span>
      {label} {metrics.points} 点 / {metrics.span_days.toFixed(1)} 天 / 每
      {interval(metrics.sample_interval_seconds)}一个点
    </span>
  );
}

export function BacktestComparison({ accountId }: { accountId: number }) {
  const [runId, setRunId] = useState<number | null>(null);
  const backtestsQuery = useQuery({ queryKey: ["backtests"], queryFn: fetchBacktests });
  const comparison = useQuery({
    queryKey: ["vs-backtest", accountId, runId],
    queryFn: () => fetchBacktestComparison(accountId, runId as number),
    enabled: runId !== null,
    retry: false,
  });

  const completed = (backtestsQuery.data ?? []).filter((run) => run.status === "completed");

  return (
    <section className="cmp-panel" data-testid="backtest-comparison">
      <div className="cmp-header">
        <h3>与回测对比</h3>
        <select
          aria-label="选择回测"
          value={runId ?? ""}
          onChange={(event) => setRunId(event.target.value === "" ? null : Number(event.target.value))}
        >
          <option value="">选择一份回测…</option>
          {completed.map((run) => (
            <option key={run.id} value={run.id}>
              #{run.id} · {run.start.slice(0, 10)} → {run.end.slice(0, 10)}
            </option>
          ))}
        </select>
      </div>

      {runId === null && (
        <p className="cmp-status">
          选一份已完成的回测,把它和这个账户实际跑出来的曲线并排看。
        </p>
      )}

      {comparison.isError && (
        <p className="cmp-status cmp-status--error">
          无法加载对比:{(comparison.error as Error).message}
        </p>
      )}

      {comparison.data && (
        <>
          {comparison.data.note && <p className="cmp-note">{comparison.data.note}</p>}

          {comparison.data.backtest && comparison.data.live && (
            <table className="cmp-table">
              <thead>
                <tr>
                  <th />
                  <th>回测</th>
                  <th>这个账户</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                <Row
                  label="年化收益"
                  backtest={comparison.data.backtest.annualized_return}
                  live={comparison.data.live.annualized_return}
                  format={pct}
                  higherIsBetter
                />
                <Row
                  label="夏普"
                  backtest={comparison.data.backtest.sharpe}
                  live={comparison.data.live.sharpe}
                  format={num}
                  higherIsBetter
                />
                <Row
                  label="最大回撤"
                  backtest={comparison.data.backtest.max_drawdown}
                  live={comparison.data.live.max_drawdown}
                  format={pct}
                  higherIsBetter={false}
                />
              </tbody>
            </table>
          )}

          {/* 三周的账户对三年的回测,年化放在一起也需要读者知道这件事。 */}
          <p className="cmp-samples">
            <Sample label="回测" metrics={comparison.data.backtest} />
            {comparison.data.backtest && comparison.data.live && " · "}
            <Sample label="账户" metrics={comparison.data.live} />
          </p>

          <p className="cmp-hint">
            {/* 不写这句的话,读的人会以为"总收益"是被忘了。 */}
            只列按周期归一化、因而可比的三个指标——回测跑几个月、账户跑几天,
            总收益放在一起没有意义。账户权益已先重采样到回测的 bar 间隔:不对齐
            采样频率的话,夏普会系统性地让账户显得更差。
          </p>
        </>
      )}
    </section>
  );
}
