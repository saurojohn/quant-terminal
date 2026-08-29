/** 从一条权益曲线算绩效指标。
 *
 * **口径必须与后端 `app/backtest/metrics.py::compute_report` 逐条一致**,
 * 否则"策略 vs 基准"两个数摆在一起会比不摆更误导——读的人会以为差异来自
 * 策略,实际来自算法。所以这里的每一条都照抄后端的定义,而且
 * `curveMetrics.test.ts` 里有一条测试拿**策略自己的权益曲线**跑这个函数,
 * 要求结果与后端报告的数字吻合。那条测试是这个模块存在的前提。
 *
 * 为什么算在前端而不是后端:基准 K 线本来就已经为了画图取回来了
 * (`fetchBenchmarkKlines`),对齐逻辑也已经在 `benchmark.ts` 里。在后端
 * 再取一遍、再对齐一遍,是为了同一件事维护两份实现。
 */

export interface CurvePoint {
  ts: string;
  equity: number;
}

export interface CurveMetrics {
  totalReturn: number;
  annualizedReturn: number;
  /** 样本不足或无波动时为 null —— 与后端一致,不用 0 冒充。 */
  sharpe: number | null;
  maxDrawdown: number;
}

// **365,不是 365.25。** 后端 `metrics.py::SECONDS_PER_YEAR` 用的就是
// `365 * 24 * 3600`,这里必须照抄——"哪个更对"在这里是错的问题:两个数要
// 摆在一起比,口径一致比口径精确重要。用 365.25 时实测年化差到第四位小数
// (−0.249203 vs −0.249056),夏普与总收益却一致,正好是这一处常量的差别。
const SECONDS_PER_YEAR = 365 * 24 * 3600;

/** 由曲线自身的采样间隔推年化倍数。
 *
 * **不写死"一年 252 天"** —— 加密市场 7×24 不休市,而且本系统支持 1m 到 1d
 * 任意 bar 周期。照抄后端 `periods_per_year`。
 */
export function periodsPerYear(curve: CurvePoint[]): number {
  if (curve.length < 2) return 0;
  const span = (Date.parse(curve[curve.length - 1].ts) - Date.parse(curve[0].ts)) / 1000;
  if (!(span > 0)) return 0;
  const averageInterval = span / (curve.length - 1);
  if (!(averageInterval > 0)) return 0;
  return SECONDS_PER_YEAR / averageInterval;
}

/** 逐期简单收益率。
 *
 * **权益非正的区段收益记为 0**(照抄后端):账户已经爆了,再算"收益率"
 * 没有意义,而且负权益会让比值符号翻转、污染整条曲线。
 */
export function simpleReturns(curve: CurvePoint[]): number[] {
  const out: number[] = [];
  for (let i = 1; i < curve.length; i += 1) {
    const previous = curve[i - 1].equity;
    out.push(previous > 0 ? (curve[i].equity - previous) / previous : 0);
  }
  return out;
}

export function curveMetrics(curve: CurvePoint[]): CurveMetrics | null {
  if (curve.length < 2) return null;
  const initial = curve[0].equity;
  const final = curve[curve.length - 1].equity;
  if (!(initial > 0)) return null;

  const totalReturn = final / initial - 1;

  const ppy = periodsPerYear(curve);
  let annualizedReturn = 0;
  if (ppy > 0 && final > 0) {
    const years = (curve.length - 1) / ppy;
    if (years > 0) annualizedReturn = Math.pow(final / initial, 1 / years) - 1;
  }

  // 夏普:超额收益均值 / 标准差 × sqrt(每年期数)。无风险利率取 0,
  // 与后端 `compute_report` 的默认值一致。**标准差用 ddof=1**(样本标准差)
  // ——后端是 `np.std(excess, ddof=1)`,用总体标准差会让夏普系统性偏高。
  const returns = simpleReturns(curve);
  let sharpe: number | null = null;
  if (returns.length >= 2 && ppy > 0) {
    const mean = returns.reduce((a, b) => a + b, 0) / returns.length;
    const variance =
      returns.reduce((acc, r) => acc + (r - mean) ** 2, 0) / (returns.length - 1);
    const deviation = Math.sqrt(variance);
    if (deviation > 0) sharpe = (mean / deviation) * Math.sqrt(ppy);
  }

  // 最大回撤:相对历史高点的最大跌幅,取正数。
  let peak = curve[0].equity;
  let maxDrawdown = 0;
  for (const point of curve) {
    if (point.equity > peak) peak = point.equity;
    if (peak > 0) {
      const drawdown = (peak - point.equity) / peak;
      if (drawdown > maxDrawdown) maxDrawdown = drawdown;
    }
  }

  return { totalReturn, annualizedReturn, sharpe, maxDrawdown };
}
