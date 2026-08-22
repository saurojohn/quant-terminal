import type { AccountEquityPointOut } from "./types";

/** 账户权益曲线的派生量。
 *
 * **回撤在这里是现算的,不是后端给的。** 后端存的是原始权益采样;
 * "离历史高点差多远"是一个纯粹由那串数字决定的量,让服务端也算一遍只会
 * 多一个可能与前端不一致的来源。
 */

export interface EquitySeriesPoint {
  time: string;
  equity: number;
  /** 相对**截至该时刻**的历史高点的回撤(0.12 = 回撤 12%),恒为非负。 */
  drawdown: number;
}

export interface EquitySummary {
  first: number | null;
  last: number | null;
  peak: number | null;
  /** 当前相对历史高点的回撤。没有数据时为 null。 */
  currentDrawdown: number | null;
  /** 区间内出现过的最大回撤。 */
  maxDrawdown: number | null;
  /** 相对区间起点的累计收益率。 */
  totalReturn: number | null;
}

/** 逐点计算"截至此刻的历史高点"与相对它的回撤。
 *
 * **高点必须是"截至该时刻"的,不能用全区间最大值**:后者会让曲线早期出现
 * 一段凭空的回撤——那时候那个高点还没发生,把未来的信息画进了过去。
 * 这与回测那侧 `compute_report` 的回撤定义是同一条。
 */
export function toEquitySeries(points: AccountEquityPointOut[]): EquitySeriesPoint[] {
  let peak = -Infinity;
  const out: EquitySeriesPoint[] = [];
  for (const point of points) {
    const equity = Number(point.equity);
    if (!Number.isFinite(equity)) continue;
    peak = Math.max(peak, equity);
    out.push({
      time: point.ts,
      equity,
      // 峰值为 0 或负数时回撤没有意义(除零/符号翻转),记 0 而不是让
      // NaN 传播到图表里。
      drawdown: peak > 0 ? Math.max(0, (peak - equity) / peak) : 0,
    });
  }
  return out;
}

export function summarize(points: AccountEquityPointOut[]): EquitySummary {
  const series = toEquitySeries(points);
  if (series.length === 0) {
    return {
      first: null,
      last: null,
      peak: null,
      currentDrawdown: null,
      maxDrawdown: null,
      totalReturn: null,
    };
  }
  const first = series[0].equity;
  const last = series[series.length - 1].equity;
  const peak = Math.max(...series.map((p) => p.equity));
  return {
    first,
    last,
    peak,
    currentDrawdown: peak > 0 ? Math.max(0, (peak - last) / peak) : null,
    maxDrawdown: Math.max(...series.map((p) => p.drawdown)),
    // 起点为 0 时收益率无意义——返回 null 而不是 Infinity。
    totalReturn: first > 0 ? (last - first) / first : null,
  };
}

/** 距离设定的回撤阈值还有多远,用于给用户一个"快到了"的预警。
 *
 * 返回 0~1:1 表示已经触及阈值。**没配阈值时返回 null**——那时不存在
 * "还差多远"这个问题,画一个 0% 的进度条会暗示有一条并不存在的防线。
 */
export function drawdownHeadroom(
  currentDrawdown: number | null,
  limit: number | null,
): number | null {
  if (currentDrawdown === null || limit === null || limit <= 0) return null;
  return Math.min(1, currentDrawdown / limit);
}
