import { afterEach, describe, expect, it, vi } from "vitest";
import * as apiClient from "../api/client";
import { alignBenchmarkToEquityCurve, fetchBenchmarkKlines } from "./benchmark";
import type { Kline } from "../market/types";
import type { EquityPointOut } from "./types";

function bar(open_time: string, close: string): Kline {
  return { open_time, open: close, high: close, low: close, close, volume: "1", quote_volume: "1", trades: 1 };
}

function point(ts: string): EquityPointOut {
  return { ts, equity: "0", wallet_balance: "0", used_margin: "0", gross_exposure: "0", leverage: {} };
}

describe("alignBenchmarkToEquityCurve", () => {
  it("normalizes to the initial capital at the first benchmark close", () => {
    const klines = [bar("2024-01-01T00:00:00Z", "100"), bar("2024-01-02T00:00:00Z", "110")];
    const points = [point("2024-01-01T00:00:00Z"), point("2024-01-02T00:00:00Z")];
    const line = alignBenchmarkToEquityCurve(points, klines, 10000);
    expect(line[0].value).toBeCloseTo(10000, 6); // 100/100 * 10000
    expect(line[1].value).toBeCloseTo(11000, 6); // 110/100 * 10000
  });

  it("uses the most recent bar at-or-before each equity point, never a future bar", () => {
    // 权益采样点落在两根 K 线之间——必须用**之前**那根,不能偷看后面那根。
    const klines = [bar("2024-01-01T00:00:00Z", "100"), bar("2024-01-03T00:00:00Z", "200")];
    const points = [point("2024-01-02T00:00:00Z")]; // 介于两根之间
    const line = alignBenchmarkToEquityCurve(points, klines, 1000);
    expect(line[0].value).toBeCloseTo(1000, 6); // 仍是第一根的 100,不是第二根的 200
  });

  it("skips equity points that precede the benchmark's own history", () => {
    const klines = [bar("2024-01-05T00:00:00Z", "100")];
    const points = [point("2024-01-01T00:00:00Z"), point("2024-01-05T00:00:00Z")];
    const line = alignBenchmarkToEquityCurve(points, klines, 1000);
    expect(line).toHaveLength(1);
  });

  it("returns an empty series when there is no benchmark data at all", () => {
    expect(alignBenchmarkToEquityCurve([point("t0")], [], 1000)).toEqual([]);
  });
});

describe("fetchBenchmarkKlines", () => {
  afterEach(() => vi.restoreAllMocks());

  it("returns a single page's data untruncated when it already covers the full range", async () => {
    const klines = [bar("2024-01-01T00:00:00Z", "100"), bar("2024-01-02T00:00:00Z", "110")];
    vi.spyOn(apiClient, "fetchKlines").mockResolvedValue(klines);

    const result = await fetchBenchmarkKlines("gateio", "1d", "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z");
    expect(result.truncated).toBe(false);
    expect(result.klines).toHaveLength(2);
  });

  it("pages backward, merging and de-duplicating the overlapping boundary bar", async () => {
    // 第一页(最新的一段)最早一根还没到 start,继续往回翻一页,
    // 两页在边界上重叠的那一根不能被算成两条。
    const page1 = [bar("2024-01-02T00:00:00Z", "150"), bar("2024-01-03T00:00:00Z", "160")];
    const page2 = [bar("2024-01-01T00:00:00Z", "100"), bar("2024-01-02T00:00:00Z", "150")]; // 边界重叠
    const fetchSpy = vi
      .spyOn(apiClient, "fetchKlines")
      .mockResolvedValueOnce(page1)
      .mockResolvedValueOnce(page2);

    const result = await fetchBenchmarkKlines("gateio", "1d", "2024-01-01T00:00:00Z", "2024-01-03T00:00:00Z");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(result.klines.map((k) => k.open_time)).toEqual([
      "2024-01-01T00:00:00Z",
      "2024-01-02T00:00:00Z",
      "2024-01-03T00:00:00Z",
    ]);
    expect(result.truncated).toBe(false);
  });

  it("stops and flags truncated once it can no longer make progress within the page cap", async () => {
    // 每一页都恰好还没覆盖到 start,逼着分页机制翻到页数上限。
    let call = 0;
    vi.spyOn(apiClient, "fetchKlines").mockImplementation(async () => {
      call++;
      return [bar(`2024-0${call}-01T00:00:00Z`, "100"), bar(`2024-0${call}-02T00:00:00Z`, "110")];
    });

    const result = await fetchBenchmarkKlines("gateio", "1d", "2020-01-01T00:00:00Z", "2024-09-01T00:00:00Z");
    expect(result.truncated).toBe(true);
  });

  it("stops paging once a page returns fewer than 2 bars — no more history exists", async () => {
    const fetchSpy = vi
      .spyOn(apiClient, "fetchKlines")
      .mockResolvedValueOnce([bar("2024-01-02T00:00:00Z", "100")]) // 只有一根,已到头
      .mockResolvedValue([]);

    const result = await fetchBenchmarkKlines("gateio", "1d", "2020-01-01T00:00:00Z", "2024-01-02T00:00:00Z");
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(result.truncated).toBe(false);
  });
});
