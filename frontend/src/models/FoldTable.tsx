import { assessStability, embargoWarning } from "./foldStability";
import type { MLFoldMetricsOut, MLModelValMetricsOut } from "./types";
import "./FoldTable.css";

/** 逐折样本外结果(功能 #6)。
 *
 * 表格排在稳定性结论**下面**是有意的:先给"这个模型稳不稳"的一句话,
 * 再给支撑它的数字。反过来的话读的人要先自己把几折的 IC 扫一遍、心算
 * 有几折为正,而那正是这个组件应该替他做的事。
 */
function fmt(value: number | null | undefined, digits: number): string {
  return value === null || value === undefined ? "—" : value.toFixed(digits);
}

function shortDate(iso: string): string {
  return iso.slice(0, 10);
}

export function FoldTable({
  folds,
  metrics,
}: {
  folds: MLFoldMetricsOut[];
  metrics: MLModelValMetricsOut;
}) {
  const stability = assessStability(folds);
  const warning = embargoWarning(metrics);

  return (
    <section className="fold-table">
      <h3>逐折样本外结果</h3>

      {warning !== null && (
        <p className="fold-table-warning" data-testid="embargo-warning">
          ⚠ {warning}
        </p>
      )}

      <p
        className={`fold-table-verdict fold-table-verdict--${stability.verdict}`}
        data-testid="stability-verdict"
      >
        {stability.summary}
      </p>

      {metrics.ic_mean_std !== null && metrics.ic_mean_std !== undefined && (
        <p className="fold-table-spread">
          各折 IC 均值的标准差:{fmt(metrics.ic_mean_std, 4)}
          <span> —— 与 IC 均值 {fmt(metrics.ic_summary.mean, 4)} 放在一起看:</span>
          <span>离散度接近或超过均值,说明"平均有效"主要来自某一折。</span>
        </p>
      )}

      <div className="fold-table-wrap">
        <table>
          <thead>
            <tr>
              <th>折</th>
              <th>训练区间</th>
              <th>测试区间</th>
              <th>IC 均值</th>
              <th>IR</th>
              <th>R²</th>
              <th>RMSE</th>
              <th>训练 / 测试行数</th>
            </tr>
          </thead>
          <tbody>
            {folds.map((fold) => (
              <tr key={fold.fold}>
                <td>{fold.fold}</td>
                <td>
                  {shortDate(fold.train_start)} → {shortDate(fold.train_end)}
                </td>
                <td>
                  {shortDate(fold.test_start)} → {shortDate(fold.test_end)}
                </td>
                <td
                  className={
                    fold.ic_summary.mean !== null && fold.ic_summary.mean > 0
                      ? "fold-table-positive"
                      : fold.ic_summary.mean !== null
                        ? "fold-table-negative"
                        : undefined
                  }
                >
                  {fmt(fold.ic_summary.mean, 4)}
                </td>
                <td>{fmt(fold.ic_summary.ir, 4)}</td>
                <td>{fmt(fold.r2, 4)}</td>
                <td>{fmt(fold.rmse, 6)}</td>
                <td>
                  {fold.train_row_count} / {fold.val_row_count}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
