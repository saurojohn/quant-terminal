import { fetchKlines } from "../api/client";
import type { LinePoint } from "../chart/chartData";
import { toChartTime } from "../chart/timeUtils";
import type { Kline } from "../market/types";
import type { EquityPointOut } from "./types";

const BENCHMARK_SYMBOL = "BTC/USDT:USDT";
/** 卡片上标注基准是谁用的短标签。**基准标的目前是写死的**——资金费率套利
 * 这类策略的合理基准根本不是 BTC,把它做成回测配置的一个字段是下一步,
 * 但在那之前至少要让读的人看见现在比的是什么。 */
export const BENCHMARK_LABEL = "持有 BTC";
/** 单页最多能拿 5000 根(后端 `MAX_KLINE_LIMIT`)。真实回测样本点数可能
 * 超过这个数(实测一年期 1h 窗口有 9000+ 点),所以要分页往回拉,而不是
 * 拿一页就当作拿到了全部——`load_klines` 在 `start`+`limit` 同时给定时
 * **静默丢弃靠近 `start` 的那一段**(见后端同名函数的说明),一页不够时
 * 图会显示成"基准从回测中途才开始",看起来正常实则是错的。
 */
const PAGE_SIZE = 5000;
const MAX_PAGES = 6;

export interface BenchmarkFetchResult {
  klines: Kline[];
  /** 分页在触达 `MAX_PAGES` 时被截断——用来在 UI 上如实标注,而不是让
   * 一段静默缺失的历史看起来和真实取到的没有区别。 */
  truncated: boolean;
}

/** 分页拉取 [start, end] 区间内某标的的全部 K 线,方向与
 * `chart/KlineChart.tsx::loadMoreHistory` 一致:从 `end` 往回翻页、按
 * `open_time` 去重合并、直到覆盖到 `start` 或翻到页数上限。
 */
export async function fetchBenchmarkKlines(
  exchange: string,
  interval: string,
  start: string,
  end: string,
  /** 默认取 BTC;等权基准要按标的池逐个取,所以这里可以指定。 */
  symbol: string = BENCHMARK_SYMBOL,
): Promise<BenchmarkFetchResult> {
  const collected = new Map<string, Kline>();
  let cursor = end;
  let truncated = false;

  for (let page = 0; page < MAX_PAGES; page++) {
    const batch = await fetchKlines(exchange, symbol, interval, PAGE_SIZE, {
      start,
      end: cursor,
    });
    for (const bar of batch) collected.set(bar.open_time, bar);

    if (batch.length < 2) break; // 不足两根:再往前已经没有数据了
    const earliest = batch[0].open_time;
    if (earliest <= start) break; // 已经覆盖到起点

    cursor = earliest;
    if (page === MAX_PAGES - 1) truncated = true;
  }

  return {
    klines: [...collected.values()].sort((a, b) => a.open_time.localeCompare(b.open_time)),
    truncated,
  };
}

/** 把基准 K 线对齐到回测权益曲线的采样点上,归一化成"同样的初始资金
 * 买入并持有,現在值多少"。纯函数,不碰网络——`fetchBenchmarkKlines` 负责
 * IO,这里只负责对齐与归一化,两者分开是为了对齐逻辑能脱离网络单独测试。
 *
 * 对齐用**该采样点之前(含)最近的一根 K 线收盘价**:回测的权益采样点
 * 与基准 K 线的时间栅格不一定完全重合,用"之前最近"而不是"最接近"
 * 保证不会用到基准侧的未来价格。
 */
export function alignBenchmarkToEquityCurve(
  points: EquityPointOut[],
  klines: Kline[],
  initialCapital: number,
): LinePoint[] {
  return benchmarkEquityCurve(points, klines, initialCapital).map((p) => ({
    time: toChartTime(p.ts),
    value: p.equity,
  }));
}

/** 与 `alignBenchmarkToEquityCurve` 同一份对齐,但**保留原始时间戳**。
 *
 * 画图只需要图表时间(一个数字),而算年化/夏普要真实的采样间隔——
 * `periods_per_year` 是从时间戳自己推出来的(后端刻意不写死"一年 252 天",
 * 因为加密 7×24 不休市、而且本系统支持 1m 到 1d 任意周期)。
 *
 * 另外两者的长度可能不同:基准历史还没开始的那些采样点会被跳过。所以
 * 指标必须从这份带时间戳的序列算,不能拿权益曲线的时间戳去配图表点。
 */
export function benchmarkEquityCurve(
  points: EquityPointOut[],
  klines: Kline[],
  initialCapital: number,
): { ts: string; equity: number }[] {
  if (klines.length === 0 || points.length === 0) return [];

  const sorted = [...klines].sort((a, b) => a.open_time.localeCompare(b.open_time));
  const firstClose = Number(sorted[0].close);
  if (!(firstClose > 0)) return [];

  const result: { ts: string; equity: number }[] = [];
  let cursor = 0;
  for (const point of points) {
    while (cursor + 1 < sorted.length && sorted[cursor + 1].open_time <= point.ts) {
      cursor++;
    }
    if (sorted[cursor].open_time > point.ts) continue; // 基准历史还没开始
    const close = Number(sorted[cursor].close);
    result.push({ ts: point.ts, equity: initialCapital * (close / firstClose) });
  }
  return result;
}


/** 一段区间内基准的收益率(收盘价首末比)。取不到足够的 K 线返回 null。
 *
 * **这个函数存在的理由,是一次手工分析的结论。** 实测把
 * `volatility_adjusted_momentum` 十段窗口的收益与「同期持有 BTC」并排放:
 * **10 段里有 8 段,策略的正负与持有 BTC 完全同步**;牛市把 +117% 放大成
 * +422%,熊市跟着亏。那不是 alpha,是放大了的 beta。
 *
 * 而在并排之前,那张表上显示的是"7/10 段为正",看起来相当不错 ——
 * **"这一段是不是正收益"多半只是在问行情涨没涨,"这一段跑赢基准没有"才是
 * 在问这个策略有没有本事。**
 */
export function benchmarkReturnBetween(
  klines: Kline[],
  start: string,
  end: string,
): number | null {
  const inRange = klines.filter((k) => k.open_time >= start && k.open_time <= end);
  if (inRange.length < 2) return null;
  const first = Number(inRange[0].close);
  const last = Number(inRange[inRange.length - 1].close);
  if (!Number.isFinite(first) || !Number.isFinite(last) || first <= 0) return null;
  return last / first - 1;
}


/** 基准的两种口径。 */
export type BenchmarkKind = "btc" | "equal_weight";

export const BENCHMARK_KINDS: { kind: BenchmarkKind; label: string; hint: string }[] = [
  { kind: "btc", label: "持有 BTC", hint: "整个市场的代表,回答「不如直接拿着 BTC 吗」" },
  {
    kind: "equal_weight",
    label: "等权持有标的池",
    hint: "对选股/轮动策略,这才是对的那个基准 —— 它回答「挑标的这件事本身有没有创造价值」",
  },
];

/** 等权买入持有整个标的池的收益率:开头给每个标的分等额资金,持有到结尾。
 *
 * **对一个「从池子里挑几个」的策略来说,这才是对的基准。** 实测撞过这堵墙:
 * 把一个纯山寨组合拿去和「持有 BTC」比,2020–2026 山寨整体跑输 BTC,于是那个
 * 比较测的是**「山寨 vs BTC」**,而不是**「在山寨里选得好不好」** —— 想问的
 * 问题被基准本身挡住了。等权持有同一个池子,差额里就只剩下"挑选"这一件事。
 *
 * 收益 = 各标的毛收益的**算术平均** − 1(等额分配、期间不再平衡)。
 * 任何一个标的在这段区间里取不到足够 K 线就整体返回 null —— 用剩下的算会
 * 悄悄换掉基准的含义(变成"等权持有其中能取到数据的那几个")。
 */
export function equalWeightReturnBetween(
  klinesBySymbol: Map<string, Kline[]>,
  start: string,
  end: string,
): number | null {
  if (klinesBySymbol.size === 0) return null;
  let sum = 0;
  for (const klines of klinesBySymbol.values()) {
    const r = benchmarkReturnBetween(klines, start, end);
    if (r === null) return null;
    sum += 1 + r;
  }
  return sum / klinesBySymbol.size - 1;
}


/** 等权持有整个标的池的**权益曲线**(单次回测视图要拿它算夏普/回撤,
 *  不能只有一个收益率)。
 *
 *  实现上就是把每个标的按 `本金/N` 各跑一条 `benchmarkEquityCurve`,再逐点
 *  相加 —— 等额分配、期间不再平衡,与 `equalWeightReturnBetween` 同一口径。
 *  复用那个函数而不是另写一遍对齐逻辑:两处口径必须一致,而"看起来一样的
 *  两段对齐代码"正是最容易悄悄分叉的东西。
 *
 *  任何一个标的对不齐(长度不等)就整体返回空 —— 与
 *  `equalWeightReturnBetween` 同一条理由:用剩下的算会换掉基准的含义。
 */
export function equalWeightEquityCurve(
  points: EquityPointOut[],
  klinesBySymbol: Map<string, Kline[]>,
  initialCapital: number,
): { ts: string; equity: number }[] {
  const n = klinesBySymbol.size;
  if (n === 0 || points.length === 0) return [];

  // **按时间戳对齐,不能假设各条曲线一样长。** `benchmarkEquityCurve` 会
  // **跳过**基准历史还没开始的那些点(见它里面那句 `continue`),所以各标的
  // 上市时间不同时,几条曲线的长度天然就不一样。
  //
  // 第一版这里写的是"长度不等就整体放弃",实测当场把整个基准打成了空:
  // 回测 #93 的池子里 SOL 比 BTC 晚上市 11 天,两条曲线必然不等长。
  //
  // 对齐到**所有标的都已有价格**的那些时刻,是等权组合唯一说得通的口径:
  // 在最后一个成分股上市之前,这个组合根本没法成立。
  const curves = [...klinesBySymbol.values()].map(
    (kl) => new Map(benchmarkEquityCurve(points, kl, initialCapital / n).map((p) => [p.ts, p.equity])),
  );
  const result: { ts: string; equity: number }[] = [];
  for (const point of points) {
    let sum = 0;
    let complete = true;
    for (const curve of curves) {
      const value = curve.get(point.ts);
      if (value === undefined) {
        complete = false;
        break;
      }
      sum += value;
    }
    if (complete) result.push({ ts: point.ts, equity: sum });
  }
  return result;
}
