import { describe, expect, it } from "vitest";
import { ema, macd, rsi, sma } from "./indicators";

describe("sma", () => {
  it("窗口不足时为 null,凑够 period 根后开始输出", () => {
    // 窗口 [1,2,3]=2, [2,3,4]=3, [3,4,5]=4 —— 手算逐项核对。
    expect(sma([1, 2, 3, 4, 5], 3)).toEqual([null, null, 2, 3, 4]);
  });

  it("period=1 时等于原序列", () => {
    expect(sma([5, 3, 8], 1)).toEqual([5, 3, 8]);
  });

  it("数据总量不足 period 时全为 null", () => {
    expect(sma([1, 2], 5)).toEqual([null, null]);
  });

  it("非正 period 抛出异常", () => {
    expect(() => sma([1, 2, 3], 0)).toThrow();
  });
});

describe("ema", () => {
  it("种子取前 period 根的简单平均,此后按 EMA 公式递推", () => {
    // period=3, k=0.5:种子 avg(1,2,3)=2;
    // 之后 prev = value*0.5 + prev*0.5,逐项手算。
    expect(ema([1, 2, 3, 4, 5], 3)).toEqual([null, null, 2, 3, 4]);
  });

  it("对突变更敏感,结果与同参数 SMA 不同", () => {
    // period=3,k=0.5;种子 avg(1,1,1)=1;
    // idx3: 1*0.5+1*0.5=1;idx4: 10*0.5+1*0.5=5.5(SMA 同位置是 4)。
    const result = ema([1, 1, 1, 1, 10], 3);
    expect(result).toEqual([null, null, 1, 1, 5.5]);
    expect(result[4]).not.toBe(sma([1, 1, 1, 1, 10], 3)[4]);
  });

  it("非正 period 抛出异常", () => {
    expect(() => ema([1, 2, 3], -1)).toThrow();
  });
});

describe("macd", () => {
  it("对等差数列,MACD 线在两条 EMA 都启动后收敛为常数", () => {
    // fast=2 (k=2/3), slow=3 (k=0.5),signal=2,输入等差数列 1..7。
    // 手算见 PR 描述:fastEma=[.,1.5,2.5,3.5,4.5,5.5,6.5]
    //                slowEma=[.,.,2,3,4,5,6]
    //                macd   =[.,.,0.5,0.5,0.5,0.5,0.5]
    //                signal =[.,.,.,0.5,0.5,0.5,0.5](种子在 idx3)
    //                hist   =[.,.,.,0,0,0,0]
    const { macd: macdLine, signal, histogram } = macd([1, 2, 3, 4, 5, 6, 7], 2, 3, 2);

    expect(macdLine).toEqual([null, null, 0.5, 0.5, 0.5, 0.5, 0.5]);
    expect(signal).toEqual([null, null, null, 0.5, 0.5, 0.5, 0.5]);
    expect(histogram).toEqual([null, null, null, 0, 0, 0, 0]);
  });

  it("柱状图恒等于 MACD 线减信号线(在两者都有值的地方)", () => {
    const { macd: macdLine, signal, histogram } = macd(
      [10, 12, 11, 15, 14, 18, 20, 19, 23, 25, 22, 27],
      2,
      4,
      3,
    );
    for (let i = 0; i < histogram.length; i++) {
      if (macdLine[i] === null || signal[i] === null) {
        expect(histogram[i]).toBeNull();
      } else {
        expect(histogram[i]).toBeCloseTo((macdLine[i] as number) - (signal[i] as number), 10);
      }
    }
  });

  it("输出长度恒等于输入长度", () => {
    const { macd: macdLine, signal, histogram } = macd([1, 2, 3], 12, 26, 9);
    expect(macdLine).toHaveLength(3);
    expect(signal).toHaveLength(3);
    expect(histogram).toHaveLength(3);
  });
});

describe("rsi", () => {
  it("持续上涨时 RSI 恒为 100(平均跌幅为 0,不做除法)", () => {
    expect(rsi([1, 2, 3, 4, 5], 3)).toEqual([null, null, null, 100, 100]);
  });

  it("涨跌交替序列,逐点手算核对(period=3)", () => {
    // 序列 1,2,1,2,1,2,1;算式见 indicators.test.ts 对应的 PR 描述。
    const result = rsi([1, 2, 1, 2, 1, 2, 1], 3);
    expect(result[0]).toBeNull();
    expect(result[1]).toBeNull();
    expect(result[2]).toBeNull();
    expect(result[3]).toBeCloseTo(200 / 3, 10);
    expect(result[4]).toBeCloseTo(100 - 100 / 1.8, 10);
    expect(result[5]).toBeCloseTo(100 - 100 / 2.7, 10);
    expect(result[6]).toBeCloseTo(100 - (4700 / 81), 10);
  });

  it("价格完全不变时,RSI 按定义取 100 而不是做 0/0 除法", () => {
    // 价格不变 → avgGain=0 且 avgLoss=0。代码的判据只看 avgLoss===0,
    // 不管 avgGain 是不是也是 0,统一给 100——这是刻意的选择,理由是
    // "平均跌幅为 0"这件事本身就该判定为强势,不该因为涨幅恰好也是 0
    // 就退化成一个容易被误读成"中性"的 50。这条测试把这个选择钉住,
    // 防止日后被"看起来更合理"的 50 悄悄改掉。
    expect(rsi([5, 5, 5, 5, 5], 3)[3]).toBe(100);
  });

  it("输出长度恒等于输入长度,且不足 period+1 根时全为 null", () => {
    expect(rsi([1, 2, 3], 14)).toEqual([null, null, null]);
  });

  it("非正 period 抛出异常", () => {
    expect(() => rsi([1, 2, 3], 0)).toThrow();
  });
});
