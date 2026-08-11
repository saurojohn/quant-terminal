export interface MarketRow {
  exchange: string;
  symbol: string;
  price: number | null;
  changePct: number | null;
  quoteVolume: number | null;
  fundingRate: number | null;
  nextFundingTime: string;
  openInterest: number | null;
  watched: boolean;
}

export type SortKey =
  | "symbol"
  | "exchange"
  | "price"
  | "changePct"
  | "quoteVolume"
  | "fundingRate"
  | "openInterest";

export type SortDirection = "asc" | "desc";

/** `null` 排在末尾,与方向无关——数据缺失不该在"最大"和"最小"之间跳来跳去,
 * 用户对同一份不完整数据做升序/降序切换时,缺失行应当稳定地留在原地。
 *
 * **null 的判定必须在乘 `sign` 之前完成**,不能和数值比较共用同一个符号:
 * 若把 `a===null → 1` 也乘以降序的 `sign=-1`,缺失行会被送到最前面而不是
 * 留在最后——早期实现就是这么错的,`sorting.test.ts` 的降序用例直接测出。
 */
export function sortRows(rows: MarketRow[], key: SortKey, direction: SortDirection): MarketRow[] {
  const sign = direction === "asc" ? 1 : -1;
  return [...rows].sort((rowA, rowB) => {
    const a = rowA[key];
    const b = rowB[key];
    if (a === null && b === null) return 0;
    if (a === null) return 1;
    if (b === null) return -1;
    if (typeof a === "string" && typeof b === "string") return sign * a.localeCompare(b);
    return sign * ((a as number) - (b as number));
  });
}

export function filterRows(
  rows: MarketRow[],
  { search, exchange, watchlistOnly }: { search: string; exchange: string | null; watchlistOnly: boolean },
): MarketRow[] {
  const needle = search.trim().toUpperCase();
  return rows.filter((row) => {
    if (exchange !== null && row.exchange !== exchange) return false;
    if (watchlistOnly && !row.watched) return false;
    if (needle !== "" && !row.symbol.toUpperCase().includes(needle)) return false;
    return true;
  });
}
