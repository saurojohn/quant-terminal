import type { FactorOut } from "../screener/types";
import "./FactorLibrary.css";

export function FactorLibrary({ factors }: { factors: FactorOut[] }) {
  if (factors.length === 0) {
    return <p className="factor-library-status">因子库为空</p>;
  }
  return (
    <table className="factor-library" data-testid="factor-library">
      <thead>
        <tr>
          <th>因子</th>
          <th>说明</th>
          <th>回看窗口</th>
        </tr>
      </thead>
      <tbody>
        {factors.map((f) => (
          <tr key={f.name}>
            <td>{f.name}</td>
            <td>{f.description}</td>
            <td>{f.lookback}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
