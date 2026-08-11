import { describe, expect, it } from "vitest";
import { filterRows, sortRows, type MarketRow } from "./sorting";

function row(overrides: Partial<MarketRow> = {}): MarketRow {
  return {
    exchange: "gateio",
    symbol: "BTC/USDT:USDT",
    price: 60000,
    changePct: 1,
    quoteVolume: 1000,
    fundingRate: 0.01,
    nextFundingTime: "2026-01-01T00:00:00Z",
    openInterest: 100,
    watched: false,
    ...overrides,
  };
}

describe("sortRows", () => {
  it("按数值列升序排序", () => {
    const rows = [row({ symbol: "A", price: 300 }), row({ symbol: "B", price: 100 }), row({ symbol: "C", price: 200 })];
    const sorted = sortRows(rows, "price", "asc").map((r) => r.symbol);
    expect(sorted).toEqual(["B", "C", "A"]);
  });

  it("按数值列降序排序", () => {
    const rows = [row({ symbol: "A", price: 300 }), row({ symbol: "B", price: 100 })];
    expect(sortRows(rows, "price", "desc").map((r) => r.symbol)).toEqual(["A", "B"]);
  });

  it("按字符串列排序", () => {
    const rows = [row({ symbol: "ETH/USDT:USDT" }), row({ symbol: "BTC/USDT:USDT" })];
    expect(sortRows(rows, "symbol", "asc").map((r) => r.symbol)).toEqual([
      "BTC/USDT:USDT",
      "ETH/USDT:USDT",
    ]);
  });

  it("null 值无论升序降序都排在末尾 —— 数据缺失不该在两端跳动", () => {
    const rows = [row({ symbol: "A", changePct: null }), row({ symbol: "B", changePct: 5 }), row({ symbol: "C", changePct: -5 })];
    expect(sortRows(rows, "changePct", "asc").map((r) => r.symbol)).toEqual(["C", "B", "A"]);
    expect(sortRows(rows, "changePct", "desc").map((r) => r.symbol)).toEqual(["B", "C", "A"]);
  });

  it("不修改原数组", () => {
    const rows = [row({ symbol: "A", price: 300 }), row({ symbol: "B", price: 100 })];
    const original = [...rows];
    sortRows(rows, "price", "asc");
    expect(rows).toEqual(original);
  });
});

describe("filterRows", () => {
  const rows = [
    row({ exchange: "gateio", symbol: "BTC/USDT:USDT", watched: true }),
    row({ exchange: "binance", symbol: "BTC/USDT:USDT", watched: false }),
    row({ exchange: "gateio", symbol: "ETH/USDT:USDT", watched: false }),
  ];

  it("按交易所筛选", () => {
    const result = filterRows(rows, { search: "", exchange: "binance", watchlistOnly: false });
    expect(result).toHaveLength(1);
    expect(result[0].exchange).toBe("binance");
  });

  it("exchange 为 null 时不筛选", () => {
    expect(filterRows(rows, { search: "", exchange: null, watchlistOnly: false })).toHaveLength(3);
  });

  it("搜索按 symbol 子串匹配,大小写不敏感", () => {
    const result = filterRows(rows, { search: "eth", exchange: null, watchlistOnly: false });
    expect(result).toHaveLength(1);
    expect(result[0].symbol).toBe("ETH/USDT:USDT");
  });

  it("仅看自选时只保留 watched=true 的行", () => {
    const result = filterRows(rows, { search: "", exchange: null, watchlistOnly: true });
    expect(result).toHaveLength(1);
    expect(result[0].exchange).toBe("gateio");
    expect(result[0].watched).toBe(true);
  });

  it("三个筛选条件可以叠加", () => {
    const result = filterRows(rows, { search: "btc", exchange: "gateio", watchlistOnly: true });
    expect(result).toHaveLength(1);
  });

  it("搜索词两端空格不影响匹配", () => {
    const result = filterRows(rows, { search: "  eth  ", exchange: null, watchlistOnly: false });
    expect(result).toHaveLength(1);
  });
});
