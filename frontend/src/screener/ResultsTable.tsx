import type { ScreenerResultItem } from "./types";
import "./ResultsTable.css";

function heatColor(rankPct: number | null): string {
  if (rankPct === null) return "transparent";
  // 0 -> 红 (0.85, 0.35, 0.35), 1 -> 绿 (0.35, 0.75, 0.45),按分位数线性插值。
  const r = Math.round(217 - rankPct * 128);
  const g = Math.round(89 + rankPct * 103);
  const b = Math.round(89 + rankPct * 26);
  return `rgba(${r}, ${g}, ${b}, 0.35)`;
}

export function ResultsTable({
  factorNames,
  items,
  onSelect,
}: {
  factorNames: string[];
  items: ScreenerResultItem[];
  onSelect: (exchange: string, symbol: string) => void;
}) {
  if (items.length === 0) {
    return <p className="results-table-status">没有匹配的标的</p>;
  }

  return (
    <div className="results-table-wrap">
      <table className="results-table" data-testid="screener-results">
        <thead>
          <tr>
            <th>交易所</th>
            <th>合约</th>
            {factorNames.map((name) => (
              <th key={name}>{name}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {items.map((item) => (
            <tr
              key={`${item.exchange}:${item.symbol}`}
              className="results-table-row"
              onClick={() => onSelect(item.exchange, item.symbol)}
            >
              <td>{item.exchange}</td>
              <td>{item.symbol}</td>
              {factorNames.map((name) => {
                const fv = item.factors[name];
                return (
                  <td key={name} style={{ background: heatColor(fv?.rank_pct ?? null) }}>
                    {fv ? fv.value.toFixed(4) : "—"}
                    {fv?.rank_pct != null && (
                      <span className="results-table-rank"> ({(fv.rank_pct * 100).toFixed(0)}%)</span>
                    )}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
