import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchInstruments } from "../api/client";
import { useInstrumentStore } from "./instrumentStore";

/** 顶栏"交易所切换 + 全局标的选择器"——选中的结果写进 `instrumentStore`,
 * 看盘图表和模拟盘下单面板都读同一份状态,不需要各自维护一份"当前标的"。
 * 交易所下拉只用来缩小这里的合约下拉选项,不改各面板自己的本地筛选
 * (行情列表、下单面板已经各有一份筛选,顶栏这份是独立的全局入口)。
 */
export function InstrumentSwitcher() {
  const [exchangeFilter, setExchangeFilter] = useState("all");
  const selected = useInstrumentStore((s) => s.selected);
  const select = useInstrumentStore((s) => s.select);

  const instrumentsQuery = useQuery({
    queryKey: ["instruments", "trading"],
    queryFn: () => fetchInstruments({ status: "trading" }),
  });
  const instruments = useMemo(() => instrumentsQuery.data ?? [], [instrumentsQuery.data]);

  const exchanges = useMemo(() => [...new Set(instruments.map((i) => i.exchange))].sort(), [instruments]);
  const symbols = useMemo(
    () =>
      instruments
        .filter((i) => exchangeFilter === "all" || i.exchange === exchangeFilter)
        .map((i) => `${i.exchange}:${i.symbol}`)
        .sort(),
    [instruments, exchangeFilter],
  );

  const currentValue = selected ? `${selected.exchange}:${selected.symbol}` : "";

  return (
    <div className="shell-instrument-switcher">
      <select
        aria-label="交易所"
        value={exchangeFilter}
        onChange={(e) => setExchangeFilter(e.target.value)}
      >
        <option value="all">全部交易所</option>
        {exchanges.map((ex) => (
          <option key={ex} value={ex}>
            {ex}
          </option>
        ))}
      </select>
      <select
        aria-label="当前标的"
        value={currentValue}
        onChange={(e) => {
          const [exchange, ...rest] = e.target.value.split(":");
          const symbol = rest.join(":");
          if (exchange && symbol) select(exchange, symbol);
        }}
      >
        <option value="" disabled>
          选择标的…
        </option>
        {symbols.map((key) => (
          <option key={key} value={key}>
            {key}
          </option>
        ))}
      </select>
    </div>
  );
}
