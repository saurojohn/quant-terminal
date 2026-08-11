import { describe, expect, it } from "vitest";
import { mergeOlderBars, toCandleData, toLineData } from "./chartData";
import type { Kline } from "../market/types";

function bar(openTime: string, price: string): Kline {
  return {
    open_time: openTime,
    open: price,
    high: price,
    low: price,
    close: price,
    volume: "1",
    quote_volume: "1",
    trades: 1,
  };
}

describe("mergeOlderBars", () => {
  it("按时间升序合并两批数据", () => {
    const existing = [bar("2026-01-02T00:00:00Z", "2"), bar("2026-01-03T00:00:00Z", "3")];
    const older = [bar("2026-01-01T00:00:00Z", "1")];
    const merged = mergeOlderBars(existing, older);
    expect(merged.map((b) => b.open_time)).toEqual([
      "2026-01-01T00:00:00Z",
      "2026-01-02T00:00:00Z",
      "2026-01-03T00:00:00Z",
    ]);
  });

  it("按 open_time 去重 —— 后端 end 是闭区间,新旧两批会有一根重叠", () => {
    const existing = [bar("2026-01-02T00:00:00Z", "2"), bar("2026-01-03T00:00:00Z", "3")];
    const older = [bar("2026-01-01T00:00:00Z", "1"), bar("2026-01-02T00:00:00Z", "2")];
    const merged = mergeOlderBars(existing, older);
    expect(merged).toHaveLength(3);
  });

  it("重叠时新数据覆盖旧数据(理论上应完全相同,但以新为准)", () => {
    const existing = [bar("2026-01-02T00:00:00Z", "2")];
    const older = [bar("2026-01-02T00:00:00Z", "2.5")];
    const merged = mergeOlderBars(existing, older);
    expect(merged[0].open).toBe("2.5");
  });

  it("不修改传入的数组", () => {
    const existing = [bar("2026-01-02T00:00:00Z", "2")];
    mergeOlderBars(existing, [bar("2026-01-01T00:00:00Z", "1")]);
    expect(existing).toHaveLength(1);
  });
});

describe("toCandleData", () => {
  it("映射 OHLC 并把时间转成 UTC 秒", () => {
    const result = toCandleData([bar("2026-01-01T00:00:00Z", "100")]);
    expect(result).toEqual([{ time: 1767225600, open: 100, high: 100, low: 100, close: 100 }]);
  });

  it("空输入返回空数组", () => {
    expect(toCandleData([])).toEqual([]);
  });
});

describe("toLineData", () => {
  it("跳过 null,而不是画成 0", () => {
    const bars = [bar("2026-01-01T00:00:00Z", "1"), bar("2026-01-02T00:00:00Z", "2"), bar("2026-01-03T00:00:00Z", "3")];
    const result = toLineData(bars, [null, 5, null]);
    expect(result).toEqual([{ time: 1767312000, value: 5 }]);
  });

  it("全部有效时长度与输入一致", () => {
    const bars = [bar("2026-01-01T00:00:00Z", "1"), bar("2026-01-02T00:00:00Z", "2")];
    expect(toLineData(bars, [1, 2])).toHaveLength(2);
  });
});
