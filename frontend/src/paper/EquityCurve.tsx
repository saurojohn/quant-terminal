import { useQuery } from "@tanstack/react-query";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "../shell/usePanelVisibility";
import { fetchEquityHistory } from "../api/client";
import { LineChart } from "../factor/LineChart";
import { summarize, toEquitySeries } from "./equityData";
import { money } from "./format";
import "./EquityCurve.css";

/** 账户净值曲线与回撤。
 *
 * **在这之前,模拟盘/实盘页一张图都没有。** 账户概览只有五张显示"此刻"的
 * 卡片,而"这轮亏损是什么时候开始的"这个问题在系统里查不出来——权益从来
 * 没有被记录过,只能从成交流水逐笔反推,还得把资金费并进去才算得准。
 *
 * 数据来自 `sample_account_equity` 每 5 分钟一次的采样,**worker 不启动就
 * 没有这条曲线**——与回测任务、资金费结算是同一条依赖,所以空状态要把这
 * 一点说出来,而不是显示一张会让人以为"账户没动过"的空白图。
 */
function pct(value: number | null): string {
  return value === null ? "—" : `${(value * 100).toFixed(2)}%`;
}

export function EquityCurve({ accountId }: { accountId: number }) {
  const query = useQuery({
    queryKey: ["equity-history", accountId],
    queryFn: () => fetchEquityHistory(accountId, 30),
    refetchInterval: useVisibleRefetchInterval(60_000),
  });
  useRefetchOnBecomingVisible(query.refetch);

  if (query.isLoading) return <p className="equity-curve-status">正在加载净值曲线…</p>;
  if (query.isError) {
    return (
      <p className="equity-curve-status equity-curve-status--error">
        无法加载净值曲线:{(query.error as Error).message}
      </p>
    );
  }

  const points = query.data ?? [];
  if (points.length < 2) {
    return (
      <section className="equity-curve">
        <h3>净值曲线</h3>
        <p className="equity-curve-status">
          还没有足够的权益采样。采样由后台 worker 每 5 分钟记录一次——
          <strong>worker 没在跑的话这条曲线永远是空的</strong>,与回测任务、
          资金费结算是同一条依赖。
        </p>
      </section>
    );
  }

  const series = toEquitySeries(points);
  const stats = summarize(points);

  return (
    <section className="equity-curve" data-testid="equity-curve">
      <div className="equity-curve-header">
        <h3>净值曲线(近 30 天)</h3>
        <div className="equity-curve-stats">
          <span>
            区间收益 <strong className={(stats.totalReturn ?? 0) >= 0 ? "up" : "down"}>
              {pct(stats.totalReturn)}
            </strong>
          </span>
          <span>
            历史高点 <strong>{money(String(stats.peak ?? 0))}</strong>
          </span>
          <span>
            当前回撤 <strong className={(stats.currentDrawdown ?? 0) > 0 ? "down" : undefined}>
              {pct(stats.currentDrawdown)}
            </strong>
          </span>
          <span>
            区间最大回撤 <strong>{pct(stats.maxDrawdown)}</strong>
          </span>
        </div>
      </div>

      <LineChart
        series={[
          {
            name: "权益",
            color: "#22c55e",
            points: series.map((p) => ({ time: p.time, value: p.equity })),
          },
        ]}
      />

      {/* 回撤单独画一条:它和权益不共量纲(一个是钱、一个是比例),叠在
          同一个纵轴上会让其中一条被压成直线。 */}
      <p className="equity-curve-label">回撤(相对截至该时刻的历史高点)</p>
      <LineChart
        series={[
          {
            name: "回撤",
            color: "#f87171",
            points: series.map((p) => ({ time: p.time, value: p.drawdown })),
          },
        ]}
        height={120}
      />
    </section>
  );
}
