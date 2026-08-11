import { toAttributionBars } from "./resultData";
import type { AttributionOut } from "./types";
import "./AttributionChart.css";

const BAR_AREA_HEIGHT = 160;

function formatValue(value: number): string {
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;
}

/** 盈亏归因柱状图。手写 CSS 柱状图而不是接一个图表库——四根柱子、一次性
 * 渲染,lightweight-charts 是时间序列图表库,硬套一个分类柱状图上去
 * 比自己写更别扭。
 */
export function AttributionChart({ attribution }: { attribution: AttributionOut }) {
  const bars = toAttributionBars(attribution);
  const maxAbs = Math.max(...bars.map((b) => Math.abs(b.value)), 1);

  return (
    <div className="attribution-chart">
      <div className="attribution-chart-plot" style={{ height: BAR_AREA_HEIGHT * 2 }}>
        <div className="attribution-chart-zero-line" style={{ top: BAR_AREA_HEIGHT }} />
        {bars.map((bar) => {
          const barHeight = (Math.abs(bar.value) / maxAbs) * BAR_AREA_HEIGHT;
          const isPositive = bar.value >= 0;
          return (
            <div className="attribution-chart-column" key={bar.key}>
              <div className="attribution-chart-bar-track" style={{ height: BAR_AREA_HEIGHT * 2 }}>
                <div
                  className="attribution-chart-bar"
                  data-testid={`attribution-bar-${bar.key}`}
                  style={{
                    backgroundColor: bar.color,
                    height: `${barHeight}px`,
                    top: isPositive ? BAR_AREA_HEIGHT - barHeight : BAR_AREA_HEIGHT,
                  }}
                />
              </div>
              <span className="attribution-chart-value">{formatValue(bar.value)}</span>
              <span className="attribution-chart-label">{bar.label}</span>
            </div>
          );
        })}
      </div>
      <p className="attribution-chart-total">
        钱包变动 {formatValue(Number(attribution.wallet_change))}
      </p>
    </div>
  );
}
