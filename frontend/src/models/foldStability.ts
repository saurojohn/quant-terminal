import type { MLFoldMetricsOut, MLModelValMetricsOut } from "./types";

/** 逐折样本外结果的稳定性判读(功能 #6)。
 *
 * **这个模块存在的理由**:walk-forward 相对单窗口验证多出来的信息不是
 * "平均 IC 更准了",而是"各折之间差多少"。平均 IC 0.05 可能来自五折都
 * 0.05,也可能来自四折 0 加一折 0.25——前者是个有边缘的模型,后者是那
 * 一折碰上了合适的行情。这两种情况在单窗口验证下长得一模一样。
 */

export type StabilityVerdict = "stable" | "mixed" | "unstable" | "unknown";

export interface StabilityAssessment {
  verdict: StabilityVerdict;
  /** 给人看的一句话结论,已经带上具体数字。 */
  summary: string;
  foldsPositive: number;
  totalFolds: number;
}

/** **判据是"多少折为正",不是"平均值多高"。**
 *
 * 门槛取得保守:全部折为正才算 stable,过半算 mixed,否则 unstable。
 * 这里刻意不引入 t 检验之类的显著性判定——折数通常只有个位数,那种检验
 * 在这个样本量下给出的"显著"本身就不可信,报一个假装严谨的 p 值比直接
 * 数几折为正更有害。
 */
export function assessStability(folds: MLFoldMetricsOut[]): StabilityAssessment {
  const scored = folds.filter((f) => f.ic_summary.mean !== null);
  if (scored.length < 2) {
    return {
      verdict: "unknown",
      // 单折不是"不稳定",是"没有可比的第二个观测"——这两件事必须说清楚,
      // 否则用户会以为模型被判了差评。
      summary:
        scored.length === 0
          ? "各折都没能算出 IC(横截面标的太少),无法判断稳定性"
          : "只有一折,没有可比的第二个样本外观测——把折数调到 3 以上才看得出稳不稳定",
      foldsPositive: scored.filter((f) => (f.ic_summary.mean ?? 0) > 0).length,
      totalFolds: scored.length,
    };
  }

  const positive = scored.filter((f) => (f.ic_summary.mean ?? 0) > 0).length;
  const total = scored.length;
  const ratio = positive / total;

  if (positive === total) {
    return {
      verdict: "stable",
      summary: `${total} 折 IC 全为正——各段样本外都站得住,不是某一段行情的巧合`,
      foldsPositive: positive,
      totalFolds: total,
    };
  }
  if (ratio > 0.5) {
    return {
      verdict: "mixed",
      summary: `${total} 折里 ${positive} 折为正——有边缘但不稳,换一段行情可能失效`,
      foldsPositive: positive,
      totalFolds: total,
    };
  }
  return {
    verdict: "unstable",
    summary: `${total} 折里只有 ${positive} 折为正——平均值好看也不足以拿去下单`,
    foldsPositive: positive,
    totalFolds: total,
  };
}

/** 隔离带不足时要显示的警告;够宽时返回 null(没问题就什么都不说)。 */
export function embargoWarning(metrics: MLModelValMetricsOut): string | null {
  if (metrics.walk_forward === undefined) return null;
  if (metrics.walk_forward.embargo_sufficient) return null;
  return (
    "训练集与验证集之间没有留足隔离带:标签取自未来若干根 bar,训练窗口末尾" +
    "那几根的答案落在验证窗口内部,下面这些指标偏乐观。把 val_start 往后推" +
    "至少 target_horizon 根 bar 再训一次,才是这个模型真实的样本外表现。"
  );
}

/** 各折 IC 均值,按折序——给条形图用。缺失的折保留为 null,不跳过:
 * 跳过会让"第 3 折算不出来"变成"只有 4 折",读的人看不出来少了什么。 */
export function foldIcSeries(folds: MLFoldMetricsOut[]): (number | null)[] {
  return folds.map((f) => f.ic_summary.mean);
}
