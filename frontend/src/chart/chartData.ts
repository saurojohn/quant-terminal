import type { Kline } from "../market/types";
import type { Series } from "./indicators";
import { toChartTime } from "./timeUtils";

/** 把新拉到的一批(通常是"往前翻页"的更早历史)K 线并入既有集合。
 *
 * 按 `open_time` 去重、重新按时间升序排列——这两件事都不能省:
 * "拖动加载更早历史"请求的区间边界(`end`)与已有数据的最早一根很可能重叠
 * (后端 `end` 是闭区间),不去重会在时间轴上出现重复点,`lightweight-charts`
 * 对时间不严格递增的数据会直接报错或渲染错乱。
 */
export function mergeOlderBars(existing: Kline[], older: Kline[]): Kline[] {
  const byTime = new Map(existing.map((k) => [k.open_time, k]));
  for (const bar of older) byTime.set(bar.open_time, bar);
  return [...byTime.values()].sort((a, b) => a.open_time.localeCompare(b.open_time));
}

export interface CandlePoint {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

export function toCandleData(bars: Kline[]): CandlePoint[] {
  return bars.map((b) => ({
    time: toChartTime(b.open_time),
    open: Number(b.open),
    high: Number(b.high),
    low: Number(b.low),
    close: Number(b.close),
  }));
}

export interface LinePoint {
  time: number;
  value: number;
}

/** 指标序列 → 折线数据。**跳过 `null`**,而不是画成 0——0 是一个真实的
 * (通常是错误的)指标值,警戒线/预热期的缺失值不该被画成"指标恰好是 0"。
 * `lightweight-charts` 的折线系列本就允许时间轴不连续,跳过比硬塞 0 更准确。
 */
export function toLineData(bars: Kline[], values: Series): LinePoint[] {
  const points: LinePoint[] = [];
  for (let i = 0; i < bars.length; i++) {
    const v = values[i];
    if (v !== null) points.push({ time: toChartTime(bars[i].open_time), value: v });
  }
  return points;
}
