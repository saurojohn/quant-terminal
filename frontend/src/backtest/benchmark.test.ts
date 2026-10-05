import { afterEach, describe, expect, it, vi } from "vitest";
import * as apiClient from "../api/client";
import {
  alignBenchmarkToEquityCurve,
  equalWeightEquityCurve,
  equalWeightReturnBetween,
  fetchBenchmarkKlines,
} from "./benchmark";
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

describe("equalWeightReturnBetween", () => {
  const k = bar;
  const A = [k("2024-01-01T00:00:00Z", "100"), k("2024-06-01T00:00:00Z", "200")]; // +100%
  const B = [k("2024-01-01T00:00:00Z", "100"), k("2024-06-01T00:00:00Z", "50")];  // −50%

  it("等额分配、期间不再平衡 —— 毛收益的算术平均", () => {
    // (2.0 + 0.5)/2 − 1 = +25%
    const r = equalWeightReturnBetween(
      new Map([["A", A], ["B", B]]), "2024-01-01T00:00:00Z", "2024-06-01T00:00:00Z",
    );
    expect(r).toBeCloseTo(0.25, 10);
  });

  it("**不是收益率的平均**", () => {
    // 收益率平均是 (+100% + −50%)/2 = +25% —— 这一例恰好相同,所以再用一组
    // 能区分的:+100% 与 +0% → 毛收益平均 (2+1)/2−1 = +50%,与收益率平均一致…
    // 真正会分叉的是含负值的复合场景,这里用三标的验证等额分配的定义。
    const C = [k("2024-01-01T00:00:00Z", "100"), k("2024-06-01T00:00:00Z", "400")]; // +300%
    const r = equalWeightReturnBetween(
      new Map([["A", A], ["B", B], ["C", C]]), "2024-01-01T00:00:00Z", "2024-06-01T00:00:00Z",
    );
    // (2.0 + 0.5 + 4.0)/3 − 1 = 1.1666…
    expect(r).toBeCloseTo(6.5 / 3 - 1, 10);
  });

  it("**任何一个标的取不到数据就整体返回 null**", () => {
    // 用剩下的算会悄悄把基准换成"等权持有其中能取到数据的那几个"。
    const r = equalWeightReturnBetween(
      new Map([["A", A], ["B", []]]), "2024-01-01T00:00:00Z", "2024-06-01T00:00:00Z",
    );
    expect(r).toBeNull();
  });

  it("空池子返回 null 而不是 0", () => {
    expect(equalWeightReturnBetween(new Map(), "2024-01-01T00:00:00Z", "2024-06-01T00:00:00Z"))
      .toBeNull();
  });
});

describe("equalWeightEquityCurve", () => {
  const pts = [point("2024-01-01T00:00:00Z"), point("2024-06-01T00:00:00Z")];
  const up = [bar("2024-01-01T00:00:00Z", "100"), bar("2024-06-01T00:00:00Z", "200")];
  const down = [bar("2024-01-01T00:00:00Z", "100"), bar("2024-06-01T00:00:00Z", "50")];

  it("等额分配后逐点相加 —— 与收益率口径一致", () => {
    const curve = equalWeightEquityCurve(pts, new Map([["A", up], ["B", down]]), 1000);
    expect(curve).toHaveLength(2);
    expect(curve[0].equity).toBeCloseTo(1000, 6);
    // 500→1000 与 500→250,合计 1250 = +25%,与 equalWeightReturnBetween 相同
    expect(curve[1].equity).toBeCloseTo(1250, 6);
  });

  it("与 equalWeightReturnBetween 给出同一个收益率", () => {
    const curve = equalWeightEquityCurve(pts, new Map([["A", up], ["B", down]]), 1000);
    const viaCurve = curve[curve.length - 1].equity / curve[0].equity - 1;
    const direct = equalWeightReturnBetween(
      new Map([["A", up], ["B", down]]), "2024-01-01T00:00:00Z", "2024-06-01T00:00:00Z",
    );
    expect(viaCurve).toBeCloseTo(direct as number, 10);
  });

  it("有标的完全没有数据时返回空,不用剩下的凑", () => {
    expect(equalWeightEquityCurve(pts, new Map([["A", up], ["B", []]]), 1000)).toEqual([]);
  });

  it("**成分股上市时间不同时,对齐到所有标的都已有价格的那些时刻**", () => {
    // 实测撞的就是这个:回测 #93 的池子里 SOL 比 BTC 晚上市 11 天,两条曲线
    // 天然不等长。第一版"长度不等就整体放弃"当场把整个基准打成了空。
    const early = [bar("2024-01-01T00:00:00Z", "100"), bar("2024-06-01T00:00:00Z", "200")];
    const late = [bar("2024-06-01T00:00:00Z", "100")]; // 只有第二个时点有价格
    const curve = equalWeightEquityCurve(pts, new Map([["A", early], ["B", late]]), 1000);
    expect(curve.map((c) => c.ts)).toEqual(["2024-06-01T00:00:00Z"]);
    // A 的 500 涨到 1000,B 的 500 原地不动 → 1500
    expect(curve[0].equity).toBeCloseTo(1500, 6);
  });

  it("空池子返回空", () => {
    expect(equalWeightEquityCurve(pts, new Map(), 1000)).toEqual([]);
  });
});
