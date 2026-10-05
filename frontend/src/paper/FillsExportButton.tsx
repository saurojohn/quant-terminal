import { useState } from "react";
import { fetchPaperFills } from "../api/client";
import { buildFillsCsv, fillsCsvFilename } from "./fillsCsv";
import "./FillsExportButton.css";

/** 导出成交流水 CSV。
 *
 * **导出的是按区间重新拉的一份,不是屏幕上那 200 行**——表格默认只取最近
 * 200 笔,拿它当"这个月的全部成交"导出去对账,会少掉的那部分不会有任何提示。
 *
 * 后端 `limit` 封顶 5000。**取满 5000 时必须说出来**:一份被悄悄截断的对账
 * 文件比没有这个功能更糟,因为它看起来是完整的。
 */
const EXPORT_LIMIT = 5000;

const RANGES = [
  { days: 7, label: "近 7 天" },
  { days: 30, label: "近 30 天" },
  { days: 90, label: "近 90 天" },
  { days: 365, label: "近一年" },
] as const;

export function FillsExportButton({ accountId }: { accountId: number }) {
  const [days, setDays] = useState<number>(30);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  async function exportCsv() {
    setBusy(true);
    setNote(null);
    try {
      const fills = await fetchPaperFills(accountId, { days, limit: EXPORT_LIMIT });
      if (fills.length === 0) {
        setNote("这段时间没有成交,未生成文件。");
        return;
      }
      const blob = new Blob([buildFillsCsv(fills)], { type: "text/csv;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = fillsCsvFilename(accountId, days, new Date());
      link.click();
      URL.revokeObjectURL(url);
      setNote(
        fills.length >= EXPORT_LIMIT
          ? `已导出 ${fills.length} 笔,但这正是单次上限——更早的成交没有包含进来,请缩短区间分批导出。`
          : `已导出 ${fills.length} 笔。`,
      );
    } catch (error) {
      setNote(`导出失败:${(error as Error).message}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="fills-export" data-testid="fills-export">
      <select
        aria-label="导出区间"
        value={days}
        onChange={(event) => setDays(Number(event.target.value))}
        disabled={busy}
      >
        {RANGES.map((range) => (
          <option key={range.days} value={range.days}>
            {range.label}
          </option>
        ))}
      </select>
      <button type="button" onClick={exportCsv} disabled={busy}>
        {busy ? "导出中…" : "导出 CSV"}
      </button>
      {note && (
        <span className="fills-export-note" data-testid="fills-export-note">
          {note}
        </span>
      )}
    </div>
  );
}
