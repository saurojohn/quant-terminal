import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  BENCHMARK_KINDS,
  benchmarkReturnBetween,
  equalWeightReturnBetween,
  fetchBenchmarkKlines,
  type BenchmarkKind,
} from "./benchmark";
import { fetchBacktest } from "../api/client";
import type { Kline } from "../market/types";
import { fetchSweep } from "../api/client";
import {
  SWEEP_SORT_METRICS,
  bestPointRunId,
  metricValue,
  sortPoints,
  type SweepSortKey,
  neighbourhoods,
  sortByWorstNeighbour,
  type Neighbourhood,
  WINDOW_AXIS,
  hasWindowAxis,
  outOfSampleRows,
  type OutOfSampleRow,
} from "./sweepGrid";
import type { SweepPointOut } from "./types";
import "./SweepResults.css";

/** 一次参数扫描的结果表:一行一个网格点,被扫的参数各占一列。
 *
 * **表格而不是热力图**是有意的:热力图只在恰好扫两个参数时读得懂,扫一个
 * 或三个以上就退化成一堆没法排布的方块;而且它天生只能显示一个指标,
 * 掩盖"收益最高那格夏普其实垫底"这类最值得看见的情况。
 */
export function SweepResults({ sweepId, onBack }: { sweepId: number; onBack: () => void }) {
  const [byNeighbourhood, setByNeighbourhood] = useState(false);
  const [sortKey, setSortKey] = useState<SweepSortKey>("total_return");
  // 有窗口轴时**默认就进样本外视图**:用户特地把区间切开跑了 N 遍,想看的
  // 就是这个;把它藏在一个复选框后面等于把这次扫描的产出藏起来。
  const [outOfSample, setOutOfSample] = useState(true);
  // **默认仍是持有 BTC**,与这个选择器加入之前一致。
  const [benchmarkKind, setBenchmarkKind] = useState<BenchmarkKind>("btc");

  const query = useQuery({
    queryKey: ["sweep", sweepId],
    queryFn: () => fetchSweep(sweepId),
    // 还有点没跑完就继续轮询——一次扫描要跑几十个回测,用户会一直开着这一页看。
    refetchInterval: (q) => {
      const d = q.state.data;
      if (d === undefined) return 2000;
      return d.completed_points + d.failed_points < d.total_points ? 2000 : false;
    },
    refetchIntervalInBackground: true,
  });

  // 逐窗口的基准收益。**必须在任何 early return 之前声明**(hooks 规则),
  // 所以这里从 `query.data` 取值而不是从下面的 `sweep`。
  const points = query.data?.points ?? [];
  const labelled = points.filter((p) => typeof p.params[WINDOW_AXIS] === "string");
  const spanStart = labelled.reduce<string | null>(
    (acc, p) => (acc === null || p.start < acc ? p.start : acc), null);
  const spanEnd = labelled.reduce<string | null>(
    (acc, p) => (acc === null || p.end > acc ? p.end : acc), null);
  const interval = String(query.data?.points[0]?.params.interval ?? "1d");

  const benchmarkQuery = useQuery({
    queryKey: ["sweep-benchmark", sweepId, spanStart, spanEnd, benchmarkKind],
    enabled: spanStart !== null && spanEnd !== null,
    queryFn: async () => {
      const start = spanStart as string;
      const end = spanEnd as string;
      let per: (a: string, b: string) => number | null;

      if (benchmarkKind === "btc") {
        const { klines } = await fetchBenchmarkKlines("gateio", interval, start, end);
        per = (a, b) => benchmarkReturnBetween(klines, a, b);
      } else {
        // 标的池从任意一个格点的回测详情里取——同一次扫描的所有格点共用一个
        // 标的池,拿第一个就够,不必给扫描接口再加一个字段。
        const detail = await fetchBacktest(labelled[0].run_id);
        const symbols = (detail.params.symbols as string[] | undefined) ?? [];
        const exchange = String(detail.params.exchange ?? "gateio");
        // 分页取,理由同 `BacktestResults`:limit=5000 拿到的是最新的
        // 5000 根,长区间上会静默截断成后半段。
        const bySymbol = new Map<string, Kline[]>();
        for (const symbol of symbols) {
          const { klines } = await fetchBenchmarkKlines(exchange, interval, start, end, symbol);
          bySymbol.set(symbol, klines);
        }
        per = (a, b) => equalWeightReturnBetween(bySymbol, a, b);
      }

      // 标签 → 该段基准收益。**用每个格点自己的 start/end,不解析标签文本。**
      const byWindow = new Map<string, number | null>();
      for (const point of labelled) {
        const label = String(point.params[WINDOW_AXIS]);
        if (byWindow.has(label)) continue;
        byWindow.set(label, per(point.start, point.end));
      }
      return byWindow;
    },
  });

  if (query.isLoading) return <p className="sweep-results-status">正在加载扫描结果…</p>;
  if (query.isError || query.data === undefined) {
    return <p className="sweep-results-status sweep-results-status--error">无法加载扫描 #{sweepId}</p>;
  }

  const sweep = query.data;
  const paramNames = Object.keys(sweep.grid).sort();
  const windowed = hasWindowAxis(sweep.grid);
  const showOutOfSample = windowed && outOfSample;
  const windowLabels = (sweep.grid[WINDOW_AXIS] ?? []).map(String);
  const oosRows = showOutOfSample
    ? outOfSampleRows(sweep.points, sweep.grid, sortKey, benchmarkQuery.data)
    : [];
  const stats = neighbourhoods(sweep.points, sweep.grid, sortKey);
  const sorted = byNeighbourhood
    ? sortByWorstNeighbour(sweep.points, sweep.grid, sortKey)
    : sortPoints(sweep.points, sortKey);
  // **有窗口轴时不评"最好的一格"。** 一格 =(一组参数, 某一段行情),把其中
  // 一格标绿等于说"这组参数在它表现最好的那段历史上最好"——那正是过拟合
  // 本身。绿色高亮不只是排序,它是一句断言,而这句断言在分段之后没有意义。
  const bestId = windowed ? null : bestPointRunId(sweep.points, sortKey);
  const done = sweep.completed_points + sweep.failed_points;

  return (
    <div className="sweep-results">
      <button type="button" className="sweep-results-back" onClick={onBack}>
        ← 返回
      </button>
      <h2>{sweep.name}</h2>
      <p className="sweep-results-meta">
        {sweep.strategy_key} · {sweep.total_points} 个网格点 · 已完成 {sweep.completed_points}
        {sweep.failed_points > 0 && <> · 失败 {sweep.failed_points}</>}
        {done < sweep.total_points && <> · 进行中 {sweep.total_points - done}</>}
      </p>

      <div className="sweep-results-sort">
        <label htmlFor="sweep-sort">排序指标</label>
        <select
          id="sweep-sort"
          value={sortKey}
          onChange={(e) => setSortKey(e.target.value as SweepSortKey)}
        >
          {SWEEP_SORT_METRICS.map((m) => (
            <option key={m.key} value={m.key}>
              {m.label}
            </option>
          ))}
        </select>
        {windowed && (
          <label className="sweep-results-toggle">
            <input
              type="checkbox"
              checked={outOfSample}
              onChange={(e) => setOutOfSample(e.target.checked)}
            />
            样本外视图
          </label>
        )}
        {showOutOfSample && (
          <label className="sweep-results-toggle">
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
          </label>
        )}
        {!showOutOfSample && (
          <label className="sweep-results-toggle">
            <input
              type="checkbox"
              checked={byNeighbourhood}
              onChange={(e) => setByNeighbourhood(e.target.checked)}
            />
            按邻域最差排序
          </label>
        )}
        <span className="sweep-results-hint">
          换个指标看看第一名还是不是同一格——只盯着收益最高那格调参,调出来的
          多半是过拟合。
          {/* 邻域那段只在逐格表里说得通:样本外视图根本没有这一列,留着它
              等于在解释一个屏幕上不存在的东西。 */}
          {!showOutOfSample && (
            <>
              {" "}
              <strong>「邻域最差」是挪一格之后还剩多少</strong>:自身 1.8 而两个
              邻居都只有 0.2,那 1.8 是噪声里的一根刺;三者都在 1.5 上下,这个
              参数才能用。邻居数少的格(网格边缘)证据也少,所以那一列把数量
              一起标出来。
            </>
          )}
        </span>
      </div>

      {showOutOfSample ? (
        <OutOfSampleTable
          rows={oosRows}
          windowLabels={windowLabels}
          paramNames={paramNames.filter((n) => n !== WINDOW_AXIS)}
          sortKey={sortKey}
        />
      ) : (
      <div className="sweep-results-table-wrap">
        <table className="sweep-results-table">
          <thead>
            <tr>
              {paramNames.map((name) => (
                <th key={name}>{name}</th>
              ))}
              <th>状态</th>
              {SWEEP_SORT_METRICS.map((m) => (
                <th key={m.key}>{m.label}</th>
              ))}
              <th>邻域最差</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((point) => (
              <Row
                key={point.run_id}
                point={point}
                paramNames={paramNames}
                isBest={point.run_id === bestId}
                neighbourhood={stats.get(point.run_id)}
                sortKey={sortKey}
              />
            ))}
          </tbody>
        </table>
      </div>
      )}
    </div>
  );
}

/** 逐参数组合一行,逐窗口一列,外加最差窗口。
 *
 * **这张表故意不给「最好窗口」排序**,也不按平均排。窗口不是候选项——你不能
 * 选择在哪段行情里交易,所以"它最好的一段有多好"对决策毫无用处,而它恰好是
 * 最容易被读成好消息的那个数。表里仍然把最好那段显示出来(和最差摆在一起才
 * 看得出离散度有多大),但排序只认最差。
 */
/** 把 `1/6 2025-07-15 00:00→2025-09-21 15:00` 拆成三行竖排。 */
function WindowHeader({ label }: { label: string }) {
  const space = label.indexOf(" ");
  if (space < 0) return <>{label}</>;
  const [from, to] = label.slice(space + 1).split("→");
  return (
    <>
      <span className="sweep-results-window-ordinal">{label.slice(0, space)}</span>
      <span className="sweep-results-window-range">{from?.slice(0, 10)}</span>
      <span className="sweep-results-window-range">→{to?.slice(0, 10)}</span>
    </>
  );
}

function OutOfSampleTable({
  rows,
  windowLabels,
  paramNames,
  sortKey,
}: {
  rows: OutOfSampleRow[];
  windowLabels: string[];
  paramNames: string[];
  sortKey: SweepSortKey;
}) {
  return (
    <>
      {/* **拆成一列定义,不再堆成一段。** 这段说明是随着三次研究结论一层层
          长出来的,堆在一个 <p> 里已经变成没人会读的一堵墙——而它解释的正是
          这张表唯一该被拿来做决定的那几列。 */}
      <dl className="sweep-results-oos-legend">
        <dt>最差窗口</dt>
        <dd>没见过的行情里能指望的下限。几段之间差得越远,越说明这组参数依赖
          某一段特定行情。</dd>
        <dt>跑赢基准</dt>
        <dd>
          <strong>问 alpha 的就是这一列</strong>(基准可切换)。
          <em>对选股/轮动策略,「等权持有标的池」才是对的那个基准</em>——
          它把"挑标的"这件事单独摘出来。实测拿纯山寨组合去比「持有 BTC」,
          测到的是"山寨 vs BTC"而不是"在山寨里选得好不好"。
          实测有一组参数 7/10 段为正、看着不错,而逐段与同期基准并排之后只赢了
          3 段 —— 它只是放大了的做多。
          <strong>「为正」问的是行情涨没涨,「跑赢基准」问的才是这个策略有没有本事。</strong>
        </dd>
        <dt>纯靠运气</dt>
        <dd>
          这么好的成绩纯属偶然的概率,基准取<strong>这批格点自己的胜率</strong>
          (拿不到基准数据时退回"窗口为正")。
          <strong>它大到几十个百分点,这一行就没有任何证据。</strong>
          不写死 50% 是因为长仓策略在普涨行情里本来就该多数窗口为正,
          拿 50% 当基准会把"市场涨了"读成"策略有效"。
        </dd>
      </dl>
      <div className="sweep-results-table-wrap">
        <table className="sweep-results-table" data-testid="oos-table">
          <thead>
            <tr>
              {paramNames.map((name) => (
                <th key={name}>{name}</th>
              ))}
              {/* **结论列排在逐窗口明细之前。** 十段窗口横着摆会把这几列推出
                  屏幕右边,而它们恰恰是唯一该拿来做决定的列——需要滚动才看得
                  见的东西,实际上就是没显示。明细往右滚是对的,结论不是。 */}
              <th>最差窗口</th>
              <th>跑赢基准</th>
              <th>纯靠运气</th>
              <th>最好窗口</th>
              <th>几段为正</th>
              {windowLabels.map((label) => (
                // 表头竖着排:窗口标签带了小时(那是为了让"相邻两段不重叠"
                // 看得见),横着摆十段就有几百字符宽。完整精度留在 title 里。
                <th key={label} className="sweep-results-window-col" title={label}>
                  <WindowHeader label={label} />
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.key} data-testid="oos-row">
                {paramNames.map((name) => (
                  <td key={name} className="sweep-results-param">
                    {String(row.params[name] ?? "—")}
                  </td>
                ))}
                <td className="sweep-results-worst" data-testid="oos-worst">
                  {row.worst === null ? "—" : formatValue(row.worst, sortKey)}
                </td>
                <td data-testid="oos-beat">
                  {row.beatWindows === null
                    ? "—"
                    : `${row.beatWindows}/${
                        row.perWindow.filter(
                          (v, i) => v !== null && row.benchmarkPerWindow[i] !== null,
                        ).length
                      }`}
                </td>
                {/* 概率越大越不值得信 —— 只有小到一定程度才配变色。
                    5% 不是什么神圣的线,但总得选一个,而且要让人看见它。 */}
                <td
                  className={
                    row.chanceProbability !== null && row.chanceProbability < 0.05
                      ? "sweep-results-worst"
                      : undefined
                  }
                  data-testid="oos-chance"
                >
                  {row.chanceProbability === null
                    ? "—"
                    : `${(row.chanceProbability * 100).toFixed(0)}%`}
                </td>
                <td>{row.best === null ? "—" : formatValue(row.best, sortKey)}</td>
                <td data-testid="oos-positive">
                  {row.positiveWindows === null
                    ? "—"
                    : `${row.positiveWindows}/${row.completedWindows}`}
                </td>
                {row.perWindow.map((value, i) => (
                  <td key={windowLabels[i] ?? i} className="sweep-results-window-col">
                    {value === null ? "—" : formatValue(value, sortKey)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

function Row({
  point,
  paramNames,
  isBest,
  neighbourhood,
  sortKey,
}: {
  point: SweepPointOut;
  paramNames: string[];
  isBest: boolean;
  neighbourhood: Neighbourhood | undefined;
  sortKey: SweepSortKey;
}) {
  return (
    <tr className={isBest ? "sweep-results-best" : undefined}>
      {paramNames.map((name) => (
        <td key={name} className="sweep-results-param">
          {String(point.params[name] ?? "—")}
        </td>
      ))}
      <td title={point.error ?? undefined}>
        {point.status === "completed"
          ? "完成"
          : point.status === "failed"
            ? "失败"
            : `${point.progress_pct}%`}
      </td>
      {SWEEP_SORT_METRICS.map((m) => (
        <td key={m.key}>{formatMetric(point, m.key)}</td>
      ))}
      {/* 邻居数一起显示:网格边缘的格只有一个邻居,它排在前面时证据比
          内部格少一半。判据本身不替用户加权(那是凭空发明一个权重),
          但这件事必须让人看得见。 */}
      <td className="sweep-results-neighbourhood" data-testid="neighbourhood-cell">
        {neighbourhood === undefined || neighbourhood.worstNeighbour === null ? (
          "—"
        ) : (
          <>
            {formatValue(neighbourhood.worstNeighbour, sortKey)}
            <span className="sweep-results-neighbour-count">
              {" "}
              ({neighbourhood.neighbourCount} 邻)
            </span>
          </>
        )}
      </td>
    </tr>
  );
}

function formatMetric(point: SweepPointOut, key: SweepSortKey): string {
  const value = metricValue(point, key);
  if (value === null) return "—";
  return formatValue(value, key);
}

function formatValue(value: number, key: SweepSortKey): string {
  // 收益/回撤是比率,读作百分比;夏普那几个是无量纲比值,保留四位。
  if (key === "total_return" || key === "max_drawdown") return `${(value * 100).toFixed(2)}%`;
  return value.toFixed(4);
}
