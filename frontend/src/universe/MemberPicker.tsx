import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchInstruments } from "../api/client";
import type { InstrumentRef } from "./types";
import "./MemberPicker.css";

function refKey(ref: InstrumentRef): string {
  return `${ref.exchange}:${ref.symbol}`;
}

/** 跨交易所选合约的通用控件——标的池的验收标准明确要求"支持跨交易所
 * 混合选择",与 `BacktestForm` 那种"先选一个交易所、再挑该交易所下的
 * 合约"的单交易所选择器不是同一回事,所以没有直接复用那份逻辑。
 */
export function MemberPicker({
  selected,
  onChange,
}: {
  selected: InstrumentRef[];
  onChange: (members: InstrumentRef[]) => void;
}) {
  const [search, setSearch] = useState("");
  const [exchangeFilter, setExchangeFilter] = useState("all");

  const instrumentsQuery = useQuery({
    queryKey: ["instruments", "trading"],
    queryFn: () => fetchInstruments({ status: "trading" }),
  });
  const instruments = useMemo(() => instrumentsQuery.data ?? [], [instrumentsQuery.data]);
  const exchanges = useMemo(
    () => [...new Set(instruments.map((i) => i.exchange))].sort(),
    [instruments],
  );

  const selectedKeys = new Set(selected.map(refKey));

  const filtered = instruments.filter((i) => {
    if (exchangeFilter !== "all" && i.exchange !== exchangeFilter) return false;
    if (search.trim() !== "" && !i.symbol.toLowerCase().includes(search.trim().toLowerCase())) return false;
    return true;
  });

  function toggle(ref: InstrumentRef): void {
    const key = refKey(ref);
    if (selectedKeys.has(key)) {
      onChange(selected.filter((s) => refKey(s) !== key));
    } else {
      onChange([...selected, ref]);
    }
  }

  if (instrumentsQuery.isLoading) return <p className="member-picker-status">正在加载合约列表…</p>;
  if (instrumentsQuery.isError) return <p className="member-picker-status member-picker-status--error">无法加载合约列表</p>;

  return (
    <div className="member-picker">
      <div className="member-picker-controls">
        <input
          type="text"
          placeholder="搜索合约…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <select value={exchangeFilter} onChange={(e) => setExchangeFilter(e.target.value)}>
          <option value="all">全部交易所</option>
          {exchanges.map((ex) => (
            <option key={ex} value={ex}>
              {ex}
            </option>
          ))}
        </select>
      </div>

      <div className="member-picker-selected">
        已选 {selected.length} 个:
        {selected.map((ref) => (
          <button key={refKey(ref)} type="button" className="member-picker-chip" onClick={() => toggle(ref)}>
            {ref.exchange}:{ref.symbol} ×
          </button>
        ))}
      </div>

      <ul className="member-picker-list">
        {filtered.map((instrument) => {
          const ref = { exchange: instrument.exchange, symbol: instrument.symbol };
          return (
            <li key={refKey(ref)}>
              <label>
                <input
                  type="checkbox"
                  checked={selectedKeys.has(refKey(ref))}
                  onChange={() => toggle(ref)}
                />
                {instrument.exchange}:{instrument.symbol}
              </label>
            </li>
          );
        })}
        {filtered.length === 0 && <li className="member-picker-empty">没有匹配的合约</li>}
      </ul>
    </div>
  );
}
