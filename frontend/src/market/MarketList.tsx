import { useEffect, useMemo, useState } from "react";
import { useRefetchOnBecomingVisible, useVisiblePolling } from "../shell/usePanelVisibility";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  fetchFundingStatusBatch,
  fetchInstruments,
  fetchKlinesBatch,
  fetchOpenInterestBatch,
} from "../api/client";
import type { FundingStatus, OpenInterestStatus } from "./types";
import { computeDailyStats, formatCountdown, instrumentSetKey, type DailyStats } from "./stats";
import { filterRows, sortRows, type MarketRow, type SortDirection, type SortKey } from "./sorting";
import { usePriceStore } from "./priceStore";
import { useMarketSocket } from "./useMarketSocket";
import { useWatchlistStore } from "./watchlistStore";
import { instrumentKey } from "./types";
import "./MarketList.css";

const KLINE_LOOKBACK = 25; // 见 stats.ts computeDailyStats 的说明:24h 涨跌需要 25 个价格点

const COLUMNS: { key: SortKey; label: string }[] = [
  { key: "exchange", label: "交易所" },
  { key: "symbol", label: "合约" },
  { key: "price", label: "最新价" },
  { key: "changePct", label: "24h 涨跌" },
  { key: "quoteVolume", label: "24h 成交额" },
  { key: "fundingRate", label: "资金费率" },
  { key: "openInterest", label: "持仓量" },
];

function formatNumber(value: number | null, digits = 2): string {
  if (value === null) return "—";
  return value.toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: 0 });
}

function formatPct(value: number | null): string {
  if (value === null) return "—";
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(2)}%`;
}

export function MarketList({
  onSelect,
  selected,
}: {
  onSelect?: (exchange: string, symbol: string) => void;
  selected?: { exchange: string; symbol: string } | null;
}) {
  const [search, setSearch] = useState("");
  const [exchangeFilter, setExchangeFilter] = useState<string | null>(null);
  const [watchlistOnly, setWatchlistOnly] = useState(false);
  const [sortKey, setSortKey] = useState<SortKey>("quoteVolume");
  const [sortDirection, setSortDirection] = useState<SortDirection>("desc");
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(id);
  }, []);

  const instrumentsQuery = useQuery({
    queryKey: ["instruments", "trading"],
    queryFn: () => fetchInstruments({ status: "trading" }),
    ...useVisiblePolling(60_000),
  });
  useRefetchOnBecomingVisible(instrumentsQuery.refetch);
  const instruments = useMemo(() => instrumentsQuery.data ?? [], [instrumentsQuery.data]);

  useMarketSocket(instruments);
  const livePrices = usePriceStore((state) => state.prices);
  const toggleWatch = useWatchlistStore((state) => state.toggle);
  const watchedKeys = useWatchlistStore((state) => state.keys);
  const watchedSet = useMemo(() => new Set(watchedKeys), [watchedKeys]);

  // 曾经对每个合约各发一次请求(`useQueries` 按合约数量展开)——Gate.io
  // 一家 889 个线性永续,每 30 秒就是上千次独立 HTTP 请求。改成批量查询,
  // 一次请求覆盖当前列表里全部合约,查询键按合约集合本身变化
  // (`instrumentKeys` 连接成的字符串),合约列表变了自然重新取数据。
  const instrumentRefs = useMemo(
    () => instruments.map((inst) => ({ exchange: inst.exchange, symbol: inst.symbol })),
    [instruments],
  );
  const instrumentKeys = useMemo(() => instrumentSetKey(instrumentRefs), [instrumentRefs]);


  // **24h 涨跌此前是这个页面上最后一处扇出。** 资金费与持仓量早就改成
  // 批量了(见上面那段注释),`daily-stats` 却留在了逐个请求的老路上:
  // 21 个合约 = 21 次往返,还要排浏览器每源 6 条连接的队。实测按 6 并发
  // 模拟:逐个 561–719ms,一次批量 96–109ms。
  const dailyStatsQuery = useQuery({
    queryKey: ["daily-stats-batch", instrumentKeys],
    queryFn: () => fetchKlinesBatch(instrumentRefs, "1h", KLINE_LOOKBACK),
    enabled: instrumentRefs.length > 0,
    // 合约列表**真的**变了(上新/下架)时,先接着显示上一批的数字,
    // 而不是把整列清空再填回来 —— 后者会让默认按成交额排序的表格
    // 整体重排一次再排回去。
    placeholderData: keepPreviousData,
    ...useVisiblePolling(60_000),
  });
  useRefetchOnBecomingVisible(dailyStatsQuery.refetch, instrumentRefs.length > 0);

  const statsByKey = useMemo(() => {
    const map = new Map<string, DailyStats>();
    for (const entry of dailyStatsQuery.data ?? []) {
      map.set(instrumentKey(entry.exchange, entry.symbol), computeDailyStats(entry.klines));
    }
    return map;
  }, [dailyStatsQuery.data]);

  const fundingStatusQuery = useQuery({
    queryKey: ["funding-status-batch", instrumentKeys],
    queryFn: () => fetchFundingStatusBatch(instrumentRefs),
    enabled: instrumentRefs.length > 0,
    ...useVisiblePolling(30_000),
  });
  useRefetchOnBecomingVisible(fundingStatusQuery.refetch, instrumentRefs.length > 0);
  const fundingByKey = useMemo(() => {
    const map = new Map<string, FundingStatus>();
    for (const item of fundingStatusQuery.data ?? []) {
      map.set(instrumentKey(item.exchange, item.symbol), item);
    }
    return map;
  }, [fundingStatusQuery.data]);

  const openInterestQuery = useQuery({
    queryKey: ["open-interest-batch", instrumentKeys],
    queryFn: () => fetchOpenInterestBatch(instrumentRefs),
    enabled: instrumentRefs.length > 0,
    ...useVisiblePolling(30_000),
  });
  useRefetchOnBecomingVisible(openInterestQuery.refetch, instrumentRefs.length > 0);
  const openInterestByKey = useMemo(() => {
    const map = new Map<string, OpenInterestStatus>();
    for (const item of openInterestQuery.data ?? []) {
      map.set(instrumentKey(item.exchange, item.symbol), item);
    }
    return map;
  }, [openInterestQuery.data]);

  const exchanges = useMemo(
    () => [...new Set(instruments.map((i) => i.exchange))].sort(),
    [instruments],
  );

  const rows: MarketRow[] = instruments.map((inst) => {
    const key = instrumentKey(inst.exchange, inst.symbol);
    const live = livePrices[key];
    const stats = statsByKey.get(key);
    const funding = fundingByKey.get(key);
    const oi = openInterestByKey.get(key);

    return {
      exchange: inst.exchange,
      symbol: inst.symbol,
      price: live?.price ?? null,
      changePct: stats?.changePct ?? null,
      quoteVolume: stats?.quoteVolume ?? null,
      fundingRate: funding?.current_rate !== undefined && funding?.current_rate !== null
        ? Number(funding.current_rate) * 100
        : null,
      nextFundingTime: funding?.next_funding_time ?? "",
      openInterest: oi?.oi !== undefined && oi !== null ? Number(oi.oi) : null,
      watched: watchedSet.has(key),
    };
  });

  const visibleRows = sortRows(
    filterRows(rows, { search, exchange: exchangeFilter, watchlistOnly }),
    sortKey,
    sortDirection,
  );

  function handleSort(key: SortKey): void {
    if (key === sortKey) {
      setSortDirection((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDirection("desc");
    }
  }

  if (instrumentsQuery.isLoading) {
    return <p className="market-list-status">正在加载行情列表…</p>;
  }
  if (instrumentsQuery.isError) {
    return <p className="market-list-status market-list-status--error">无法加载合约列表</p>;
  }

  return (
    <div className="market-list">
      <div className="market-list-toolbar">
        <input
          className="market-list-search"
          type="text"
          placeholder="搜索合约…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          aria-label="搜索合约"
        />
        <select
          className="market-list-exchange-filter"
          value={exchangeFilter ?? ""}
          onChange={(e) => setExchangeFilter(e.target.value === "" ? null : e.target.value)}
          aria-label="按交易所筛选"
        >
          <option value="">全部交易所</option>
          {exchanges.map((ex) => (
            <option key={ex} value={ex}>
              {ex}
            </option>
          ))}
        </select>
        <label className="market-list-watchlist-toggle">
          <input
            type="checkbox"
            checked={watchlistOnly}
            onChange={(e) => setWatchlistOnly(e.target.checked)}
          />
          仅看自选
        </label>
      </div>

      <table className="market-list-table">
        <thead>
          <tr>
            <th aria-label="自选" />
            {COLUMNS.map((col) => (
              <th key={col.key}>
                <button
                  type="button"
                  className="market-list-sort-button"
                  onClick={() => handleSort(col.key)}
                  aria-sort={
                    sortKey === col.key ? (sortDirection === "asc" ? "ascending" : "descending") : "none"
                  }
                >
                  {col.label}
                  {sortKey === col.key ? (sortDirection === "asc" ? " ▲" : " ▼") : ""}
                </button>
              </th>
            ))}
            <th>下次结算</th>
          </tr>
        </thead>
        <tbody>
          {visibleRows.map((row) => {
            const key = instrumentKey(row.exchange, row.symbol);
            const live = livePrices[key];
            const isSelected =
              selected !== null &&
              selected !== undefined &&
              selected.exchange === row.exchange &&
              selected.symbol === row.symbol;
            return (
              <tr
                key={key}
                data-testid={`market-row-${key}`}
                className={
                  onSelect
                    ? isSelected
                      ? "market-list-row market-list-row--clickable market-list-row--selected"
                      : "market-list-row market-list-row--clickable"
                    : undefined
                }
                onClick={onSelect ? () => onSelect(row.exchange, row.symbol) : undefined}
              >
                <td>
                  <button
                    type="button"
                    className={`market-list-star ${row.watched ? "market-list-star--active" : ""}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleWatch(row.exchange, row.symbol);
                    }}
                    aria-label={row.watched ? `取消自选 ${row.symbol}` : `加入自选 ${row.symbol}`}
                    aria-pressed={row.watched}
                  >
                    {row.watched ? "★" : "☆"}
                  </button>
                </td>
                <td>{row.exchange}</td>
                <td>{row.symbol}</td>
                <td
                  key={live?.version ?? 0}
                  className={
                    live?.direction === "up"
                      ? "market-list-price market-list-price--up"
                      : live?.direction === "down"
                        ? "market-list-price market-list-price--down"
                        : "market-list-price"
                  }
                >
                  {row.price !== null ? formatNumber(row.price, 4) : "—"}
                </td>
                <td className={row.changePct !== null ? (row.changePct >= 0 ? "market-list-pct-up" : "market-list-pct-down") : ""}>
                  {formatPct(row.changePct)}
                </td>
                <td>{formatNumber(row.quoteVolume, 0)}</td>
                <td>{row.fundingRate !== null ? `${row.fundingRate.toFixed(4)}%` : "—"}</td>
                <td>{formatNumber(row.openInterest, 2)}</td>
                <td>{row.nextFundingTime ? formatCountdown(row.nextFundingTime, now) : "—"}</td>
              </tr>
            );
          })}
          {visibleRows.length === 0 && (
            <tr>
              <td colSpan={COLUMNS.length + 2} className="market-list-empty">
                没有匹配的合约
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
