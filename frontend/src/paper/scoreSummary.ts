import type { ScoreSummaryOut } from "./types";

/** 把一轮调仓的打分摘要变成能在表格里一眼看懂的东西。
 *
 * **这一列回答的是"为什么是它",而不是"买了什么"。** 目标权重那一列只说
 * 这轮做多了 ETH,说不出 ETH 是模型真的看好、还是全池里最不烂的那个。
 */

/** 打分普遍是 1e-3 量级,固定小数位会显示成一串 0.000。 */
function sci(value: number): string {
  if (value === 0) return "0";
  return Math.abs(value) < 0.001 ? value.toExponential(2) : value.toFixed(4);
}

export function formatScoreSummary(summary: ScoreSummaryOut): string {
  return `${summary.universe_size} 选 ${summary.selected_size} · 最高 ${sci(summary.top_score)}`;
}

/** 全池最高分都是负的:模型预测**所有**标的都要跌,而 top-N 排名仍然给出
 * 了一个满仓组合。
 *
 * 这是一条事实陈述,不是"信心"的度量——写过一版用 edge/dispersion 算信心的,
 * 后来发现那个比值主要由 top_n 和池子大小决定,给噪声也会判"有信心"(见
 * 后端 `app/services/score_audit.py` 的模块文档)。而"最高分为负"没有这个
 * 问题:它不依赖任何阈值,直接就是模型自己说的话。
 *
 * 多空组合里不适用——`allow_short` 打开时,拿负分标的去做空正是策略的本意。
 */
export function predictsLossOnEverything(summary: ScoreSummaryOut, allowShort: boolean): boolean {
  return !allowShort && summary.top_score < 0;
}
