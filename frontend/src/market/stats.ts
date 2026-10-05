import type { Kline } from "./types";

export interface DailyStats {
  changePct: number | null;
  quoteVolume: number | null;
}

/** 从最近 25 根 1h K 线算 24h 涨跌与成交额。
 *
 * 用 25 根而不是 24 根:涨跌幅要比较"现在"与"24 小时前"两个**价格点**,
 * 24 根 bar 之间只有 23 个 24 小时前的锚点——差一根会让涨跌幅系统性地
 * 少算约 1 小时的涨跌。成交额则只累加最近 24 根(即最后 24 根,丢弃最早
 * 那根多取的),避免把涨跌幅基准之外的成交量也算进来。
 */
export function computeDailyStats(bars: Kline[]): DailyStats {
  if (bars.length < 2) {
    return { changePct: null, quoteVolume: null };
  }
  const ordered = [...bars].sort((a, b) => a.open_time.localeCompare(b.open_time));
  const anchor = Number(ordered[0].close);
  const latest = Number(ordered[ordered.length - 1].close);
  const changePct = anchor === 0 ? null : ((latest - anchor) / anchor) * 100;

  const volumeWindow = ordered.slice(Math.max(0, ordered.length - 24));
  const quoteVolume = volumeWindow.reduce((sum, bar) => sum + Number(bar.quote_volume), 0);

  return { changePct, quoteVolume };
}

/** 距结算时刻的倒计时,格式化成 `HH:MM:SS`。传入的时间已过去时返回 `"00:00:00"`
 * 而不是负数——负数在 UI 上无意义,而且下一次 REST 刷新很快就会把它纠正过来。 */
export function formatCountdown(target: string, now: Date): string {
  const diffMs = new Date(target).getTime() - now.getTime();
  if (diffMs <= 0) return "00:00:00";

  const totalSeconds = Math.floor(diffMs / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`;
}

/** 一组合约的**集合**标识,用作批量查询的 queryKey。

 * **必须与返回顺序无关。** 后端 `list_instruments` 排序里可能有并列
 * (同一个 symbol 在多家交易所上都有),并列行的先后由堆内物理顺序决定,
 * 而合约同步走 `on_conflict_do_update` 每次重写全部行——"集合没变、顺序
 * 变了"是常态。按返回顺序直接拼的话,queryKey 会凭空变成一个新的:
 * 缓存落空、24h 涨跌与成交额整列清空,而默认排序键正是成交额,整张表会
 * 先跳成 symbol 序再跳回来。
 */
export function instrumentSetKey(refs: { exchange: string; symbol: string }[]): string {
  return refs
    .map((r) => `${r.exchange}:${r.symbol}`)
    .sort()
    .join(",");
}
