import type { AccountOut } from "./types";
import { marginRatioLevel, money, pct, type MarginRatioLevel } from "./format";
import "./AccountOverview.css";

interface Card {
  label: string;
  value: string;
  level?: MarginRatioLevel;
}

function buildCards(account: AccountOut): Card[] {
  return [
    { label: "钱包余额", value: money(account.wallet_balance) },
    { label: "权益", value: money(account.equity) },
    { label: "可用保证金", value: money(account.available_margin) },
    { label: "已用保证金", value: money(account.used_margin) },
    {
      label: "保证金率",
      value: pct(account.margin_ratio),
      level: marginRatioLevel(account.margin_ratio),
    },
  ];
}

export function AccountOverview({ account }: { account: AccountOut }) {
  return (
    <section className="paper-account-overview" data-testid="paper-account-overview">
      <div className="paper-account-overview-header">
        <h3>{account.name}</h3>
        <span className="paper-account-overview-mode">
          {account.margin_mode === "cross" ? "全仓" : "逐仓"}
        </span>
      </div>
      <div className="paper-account-overview-grid">
        {buildCards(account).map((card) => (
          <div
            key={card.label}
            className={
              card.level && card.level !== "safe" && card.level !== "unknown"
                ? `paper-account-overview-card paper-account-overview-card--${card.level}`
                : "paper-account-overview-card"
            }
          >
            <span className="paper-account-overview-card-label">{card.label}</span>
            <span className="paper-account-overview-card-value">{card.value}</span>
          </div>
        ))}
      </div>
    </section>
  );
}
