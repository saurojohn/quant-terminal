// 技术指标——全部是纯函数:输入一组收盘价,输出一组指标值,不碰图表库、
// 不碰网络。这样才能脱离 `lightweight-charts`(依赖 canvas,jsdom 里测不了)
// 单独验证算法本身对不对。
//
// 对齐规则统一成一条:**输出数组长度恒等于输入长度**,数据不足的位置用
// `null` 占位,而不是截断数组。截断会让"第 N 根 K 线对应第几个指标值"
// 变成一道每次都要重新算的位移题;`null` 占位让下标天然对齐,图表库
// 拿到 `null` 也知道"这一根先不画"。

export type Series = (number | null)[];

/** 简单移动平均。窗口不足 `period` 根时该位置为 `null`。 */
export function sma(values: number[], period: number): Series {
  if (period <= 0) throw new Error(`period 必须为正,收到 ${period}`);
  const out: Series = new Array(values.length).fill(null);
  let windowSum = 0;
  for (let i = 0; i < values.length; i++) {
    windowSum += values[i];
    if (i >= period) windowSum -= values[i - period];
    if (i >= period - 1) out[i] = windowSum / period;
  }
  return out;
}

/** 指数移动平均。种子用前 `period` 根的简单平均(工业界最常见的起跑方式),
 * 从第 `period` 根之后开始按标准 EMA 递推公式滚动。 */
export function ema(values: number[], period: number): Series {
  if (period <= 0) throw new Error(`period 必须为正,收到 ${period}`);
  const out: Series = new Array(values.length).fill(null);
  if (values.length < period) return out;

  const k = 2 / (period + 1);
  let seed = 0;
  for (let i = 0; i < period; i++) seed += values[i];
  seed /= period;
  out[period - 1] = seed;

  let prev = seed;
  for (let i = period; i < values.length; i++) {
    prev = values[i] * k + prev * (1 - k);
    out[i] = prev;
  }
  return out;
}

export interface MacdResult {
  macd: Series;
  signal: Series;
  histogram: Series;
}

/** MACD = 快线 EMA − 慢线 EMA;信号线 = MACD 的 EMA;柱状图 = MACD − 信号线。
 * 默认参数 12/26/9 是整个行业的事实标准,不做成可配置只会增加参数噪音。 */
export function macd(values: number[], fast = 12, slow = 26, signalPeriod = 9): MacdResult {
  const fastEma = ema(values, fast);
  const slowEma = ema(values, slow);
  const macdLine: Series = values.map((_, i) => {
    const f = fastEma[i];
    const s = slowEma[i];
    return f === null || s === null ? null : f - s;
  });

  // 信号线是"MACD 线的 EMA",但 MACD 线前面一段是 null——EMA 的种子必须从
  // 第一个非 null 值开始数,不能把开头那串 null 当成 0 参与平均,否则信号线
  // 会被这些假的 0 拖得面目全非。做法:抽出非 null 段单独跑 `ema`,再按原下标
  // 贴回去。
  const firstValidIndex = macdLine.findIndex((v) => v !== null);
  const signal: Series = new Array(values.length).fill(null);
  if (firstValidIndex !== -1) {
    const validValues = macdLine.slice(firstValidIndex) as number[];
    const validSignal = ema(validValues, signalPeriod);
    for (let i = 0; i < validSignal.length; i++) {
      signal[firstValidIndex + i] = validSignal[i];
    }
  }

  const histogram: Series = values.map((_, i) => {
    const m = macdLine[i];
    const s = signal[i];
    return m === null || s === null ? null : m - s;
  });

  return { macd: macdLine, signal, histogram };
}

/** RSI(相对强弱指标)。前 `period` 根用简单平均起跑,此后按 Wilder 平滑
 * 递推——这是最广泛采用的实现方式(与大多数交易所/终端的默认 RSI 一致)。
 *
 * 公式:RS = 平均涨幅 / 平均跌幅,RSI = 100 − 100/(1+RS)。
 * 平均跌幅为 0(持续上涨)时 RSI 定义为 100,不做除法。
 */
export function rsi(values: number[], period = 14): Series {
  if (period <= 0) throw new Error(`period 必须为正,收到 ${period}`);
  const out: Series = new Array(values.length).fill(null);
  if (values.length <= period) return out;

  let gainSum = 0;
  let lossSum = 0;
  for (let i = 1; i <= period; i++) {
    const change = values[i] - values[i - 1];
    if (change > 0) gainSum += change;
    else lossSum += -change;
  }
  let avgGain = gainSum / period;
  let avgLoss = lossSum / period;
  out[period] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);

  for (let i = period + 1; i < values.length; i++) {
    const change = values[i] - values[i - 1];
    const gain = change > 0 ? change : 0;
    const loss = change < 0 ? -change : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
    out[i] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);
  }
  return out;
}
