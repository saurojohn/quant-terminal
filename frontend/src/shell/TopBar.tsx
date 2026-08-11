import type { ReactNode } from "react";
import { InstrumentSwitcher } from "./InstrumentSwitcher";
import { AccountSwitcher } from "./AccountSwitcher";
import "./TopBar.css";

export function TopBar({ health, extra }: { health: ReactNode; extra?: ReactNode }) {
  return (
    <header className="shell-topbar">
      <div className="shell-topbar-health">{health}</div>
      <div className="shell-topbar-controls">
        <InstrumentSwitcher />
        <AccountSwitcher />
        {extra}
      </div>
    </header>
  );
}
