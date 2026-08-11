import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createPaperAccount, fetchPaperAccounts } from "../api/client";
import type { MarginMode } from "./types";
import { money } from "./format";
import "./AccountPicker.css";

interface CreateFormState {
  name: string;
  walletBalance: string;
  marginMode: MarginMode;
  makerFee: string;
  takerFee: string;
}

function emptyCreateForm(): CreateFormState {
  return {
    name: "",
    walletBalance: "100000",
    marginMode: "cross",
    makerFee: "-0.0001",
    takerFee: "0.00075",
  };
}

function validateCreateForm(form: CreateFormState): Record<string, string> {
  const errors: Record<string, string> = {};
  if (form.name.trim() === "") errors.name = "必填";
  const balance = Number(form.walletBalance);
  if (form.walletBalance.trim() === "" || !Number.isFinite(balance) || balance <= 0) {
    errors.walletBalance = "必须为正数";
  }
  if (form.makerFee.trim() === "" || !Number.isFinite(Number(form.makerFee))) {
    errors.makerFee = "必填,且必须是数字";
  }
  if (form.takerFee.trim() === "" || !Number.isFinite(Number(form.takerFee))) {
    errors.takerFee = "必填,且必须是数字";
  }
  return errors;
}

export function AccountPicker({ onSelect }: { onSelect: (accountId: number) => void }) {
  const queryClient = useQueryClient();
  const accountsQuery = useQuery({ queryKey: ["paper-accounts"], queryFn: fetchPaperAccounts });
  const [creating, setCreating] = useState(false);
  const [form, setForm] = useState<CreateFormState>(emptyCreateForm());

  const errors = validateCreateForm(form);
  const isValid = Object.keys(errors).length === 0;

  const createMutation = useMutation({
    mutationFn: () =>
      createPaperAccount({
        name: form.name,
        settle_currency: "USDT",
        wallet_balance: form.walletBalance,
        margin_mode: form.marginMode,
        position_mode: "one_way",
        fee_config: {
          maker_fee: form.makerFee,
          taker_fee: form.takerFee,
          liquidation_fee_rate: "0",
        },
      }),
    onSuccess: (account) => {
      void queryClient.invalidateQueries({ queryKey: ["paper-accounts"] });
      onSelect(account.id);
    },
  });

  const accounts = accountsQuery.data ?? [];

  return (
    <div className="paper-account-picker">
      <h3>模拟盘账户</h3>

      {accountsQuery.isLoading && <p className="paper-account-picker-status">正在加载账户列表…</p>}
      {accountsQuery.isError && (
        <p className="paper-account-picker-status paper-account-picker-status--error">无法加载账户列表</p>
      )}

      {accounts.length > 0 && (
        <ul className="paper-account-picker-list">
          {accounts.map((account) => (
            <li key={account.id}>
              <button type="button" onClick={() => onSelect(account.id)}>
                {account.name} · {money(account.wallet_balance)} USDT ·{" "}
                {account.margin_mode === "cross" ? "全仓" : "逐仓"}
              </button>
            </li>
          ))}
        </ul>
      )}

      {!creating && (
        <button type="button" onClick={() => setCreating(true)}>
          + 新建账户
        </button>
      )}

      {creating && (
        <form
          className="paper-account-picker-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (isValid) createMutation.mutate();
          }}
        >
          <div className="paper-account-picker-row">
            <label htmlFor="ap-name">账户名</label>
            <input
              id="ap-name"
              type="text"
              value={form.name}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
            />
            {errors.name && <span className="paper-account-picker-error">{errors.name}</span>}
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="ap-balance">初始资金(USDT)</label>
            <input
              id="ap-balance"
              type="text"
              inputMode="decimal"
              value={form.walletBalance}
              onChange={(e) => setForm((f) => ({ ...f, walletBalance: e.target.value }))}
            />
            {errors.walletBalance && (
              <span className="paper-account-picker-error">{errors.walletBalance}</span>
            )}
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="ap-mode">保证金模式</label>
            <select
              id="ap-mode"
              value={form.marginMode}
              onChange={(e) => setForm((f) => ({ ...f, marginMode: e.target.value as MarginMode }))}
            >
              <option value="cross">全仓</option>
              <option value="isolated">逐仓</option>
            </select>
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="ap-maker">Maker 费率</label>
            <input
              id="ap-maker"
              type="text"
              inputMode="decimal"
              value={form.makerFee}
              onChange={(e) => setForm((f) => ({ ...f, makerFee: e.target.value }))}
            />
            {errors.makerFee && <span className="paper-account-picker-error">{errors.makerFee}</span>}
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="ap-taker">Taker 费率</label>
            <input
              id="ap-taker"
              type="text"
              inputMode="decimal"
              value={form.takerFee}
              onChange={(e) => setForm((f) => ({ ...f, takerFee: e.target.value }))}
            />
            {errors.takerFee && <span className="paper-account-picker-error">{errors.takerFee}</span>}
          </div>

          <div className="paper-account-picker-actions">
            <button type="submit" disabled={!isValid || createMutation.isPending}>
              {createMutation.isPending ? "创建中…" : "创建并使用"}
            </button>
            <button type="button" onClick={() => setCreating(false)}>
              取消
            </button>
          </div>

          {createMutation.isError && (
            <p className="paper-account-picker-status paper-account-picker-status--error">
              {(createMutation.error as Error).message}
            </p>
          )}
        </form>
      )}
    </div>
  );
}
