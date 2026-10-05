import { describe, expect, it } from "vitest";
import { computeDailyStats, formatCountdown, instrumentSetKey } from "./stats";
import type { Kline } from "./types";

function bar(openTime: string, close: string, quoteVolume: string): Kline {
  return {
    open_time: openTime,
    open: close,
    high: close,
    low: close,
    close,
    volume: "1",
    quote_volume: quoteVolume,
    trades: 1,
  };
}

describe("computeDailyStats", () => {
  it("涨跌幅用最早与最新收盘价计算", () => {
    const bars = [
      bar("2026-01-01T00:00:00Z", "100", "10"),
      bar("2026-01-01T01:00:00Z", "110", "10"),
    ];
    const { changePct } = computeDailyStats(bars);
    expect(changePct).toBeCloseTo(10);
  });

  it("跌幅算出负数", () => {
    const bars = [bar("2026-01-01T00:00:00Z", "100", "10"), bar("2026-01-01T01:00:00Z", "90", "10")];
    expect(computeDailyStats(bars).changePct).toBeCloseTo(-10);
  });

  it("不依赖输入顺序 —— 内部按时间重排序", () => {
    const outOfOrder = [
      bar("2026-01-01T01:00:00Z", "110", "10"),
      bar("2026-01-01T00:00:00Z", "100", "10"),
    ];
    expect(computeDailyStats(outOfOrder).changePct).toBeCloseTo(10);
  });

  it("成交额只累加最近 24 根,丢弃多取的第 25 根", () => {
    const bars = Array.from({ length: 25 }, (_, i) =>
      bar(`2026-01-01T${String(i).padStart(2, "0")}:00:00Z`, "100", "1"),
    );
    // 25 根每根成交额 1,若把第 0 根(多取的锚点)也算进去会得到 25,
    // 正确答案应是丢掉最早一根后的 24。
    expect(computeDailyStats(bars).quoteVolume).toBe(24);
  });

  it("不足两根数据时返回 null,而不是编造一个 0% 涨跌", () => {
    expect(computeDailyStats([bar("2026-01-01T00:00:00Z", "100", "1")])).toEqual({
      changePct: null,
      quoteVolume: null,
    });
    expect(computeDailyStats([])).toEqual({ changePct: null, quoteVolume: null });
  });

  it("锚点价格为 0 时不做除法,返回 null 而不是 Infinity", () => {
    const bars = [bar("2026-01-01T00:00:00Z", "0", "1"), bar("2026-01-01T01:00:00Z", "100", "1")];
    expect(computeDailyStats(bars).changePct).toBeNull();
  });
});

describe("formatCountdown", () => {
  it("格式化为 HH:MM:SS", () => {
    const now = new Date("2026-01-01T00:00:00Z");
    const target = new Date("2026-01-01T01:02:03Z").toISOString();
    expect(formatCountdown(target, now)).toBe("01:02:03");
  });

  it("已过去的时刻返回 00:00:00,而不是负数", () => {
    const now = new Date("2026-01-01T01:00:00Z");
    const target = new Date("2026-01-01T00:00:00Z").toISOString();
    expect(formatCountdown(target, now)).toBe("00:00:00");
  });

  it("恰好为 0 时同样是 00:00:00", () => {
    const now = new Date("2026-01-01T00:00:00Z");
    expect(formatCountdown(now.toISOString(), now)).toBe("00:00:00");
  });
});

describe("instrumentSetKey", () => {
  it("**与返回顺序无关** —— 同一组合约,顺序不同也是同一个 key", () => {
    // 这是它存在的全部理由:后端 `list_instruments` 的排序里有并列
    // (同一个 symbol 在多家交易所上都有),并列行的先后由堆内物理顺序
    // 决定,而合约同步每次都会重写全部行。顺序一变就换 queryKey 的话,
    // 缓存落空,24h 涨跌与成交额整列清空。
    const a = [
      { exchange: "gateio", symbol: "BTC/USDT:USDT" },
      { exchange: "binance", symbol: "BTC/USDT:USDT" },
      { exchange: "gateio", symbol: "ETH/USDT:USDT" },
    ];
    const b = [a[2], a[1], a[0]];
    expect(instrumentSetKey(a)).toBe(instrumentSetKey(b));
  });

  it("集合真的变了就是不同的 key", () => {
    const base = [{ exchange: "gateio", symbol: "BTC/USDT:USDT" }];
    const more = [...base, { exchange: "gateio", symbol: "ETH/USDT:USDT" }];
    expect(instrumentSetKey(base)).not.toBe(instrumentSetKey(more));
  });

  it("同 symbol 不同交易所是两个不同的合约,不能被折叠掉", () => {
    const one = [{ exchange: "gateio", symbol: "BTC/USDT:USDT" }];
    const two = [...one, { exchange: "binance", symbol: "BTC/USDT:USDT" }];
    expect(instrumentSetKey(one)).not.toBe(instrumentSetKey(two));
  });

  it("空集合是空串,不是崩", () => {
    expect(instrumentSetKey([])).toBe("");
  });
});
