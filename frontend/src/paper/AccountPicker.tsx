import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createLiveAccount,
  createPaperAccount,
  fetchLiveAccounts,
  fetchPaperAccounts,
  testLiveAccountConnection,
} from "../api/client";
import type { LiveExchangeName, MarginMode, TestConnectionOut } from "./types";
import { money } from "./format";
import "./AccountPicker.css";

interface CreateFormState {
  name: string;
  walletBalance: string;
  marginMode: MarginMode;
  makerFee: string;
  takerFee: string;
  /** 模拟盘半价差(基点)。空串 = 不收。 */
  spreadBps: string;
  /** 挂单要穿过挂单价才算成交。默认 false = 触及即成交(与此前一致)。 */
  fillRequiresTradeThrough: boolean;
}

function emptyCreateForm(): CreateFormState {
  return {
    name: "",
    walletBalance: "100000",
    marginMode: "cross",
    makerFee: "-0.0001",
    takerFee: "0.00075",
    // **默认留空 = 不收价差**,与这个字段加入之前完全一样。开着它会改变
    // 成交价,进而让既有模拟盘账户的历史权益曲线不再自洽——是不是要开、
    // 开多少,应当是一次有意识的选择。
    spreadBps: "",
    fillRequiresTradeThrough: false,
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
  if (form.spreadBps.trim() !== "") {
    const bps = Number(form.spreadBps);
    if (!Number.isFinite(bps) || bps < 0 || bps > 1000) {
      errors.spreadBps = "必须在 0 到 1000 基点之间,留空表示不收价差";
    }
  }
  if (form.takerFee.trim() === "" || !Number.isFinite(Number(form.takerFee))) {
    errors.takerFee = "必填,且必须是数字";
  }
  return errors;
}

/** 模拟盘账户列表 + 建号——原 `AccountPicker` 的全部行为,原样保留,
 * 只是从顶层组件里抽出来给"模拟盘/实盘"两个 tab 共用同一个外壳。 */
function PaperAccountSection({ onSelect }: { onSelect: (accountId: number) => void }) {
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
          // 留空 = 不收价差,与这个字段加入之前完全一样。
          spread_bps: form.spreadBps.trim() === "" ? null : form.spreadBps,
          fill_requires_trade_through: form.fillRequiresTradeThrough,
        },
      }),
    onSuccess: (account) => {
      void queryClient.invalidateQueries({ queryKey: ["paper-accounts"] });
      onSelect(account.id);
    },
  });

  const accounts = accountsQuery.data ?? [];

  return (
    <>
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

          <div className="paper-account-picker-row">
            <label htmlFor="ap-spread">半价差(基点,可留空)</label>
            <input
              id="ap-spread"
              type="text"
              inputMode="decimal"
              placeholder="留空 = 不收价差(与此前行为一致)"
              value={form.spreadBps}
              onChange={(e) => setForm((f) => ({ ...f, spreadBps: e.target.value }))}
            />
            {errors.spreadBps && (
              <span className="paper-account-picker-error">{errors.spreadBps}</span>
            )}
            <span className="paper-account-picker-hint">
              模拟盘此前<strong>完全不计价差</strong>——同一瞬间市价买与市价卖拿到同一个
              价格,一次市价往返只付两次手续费。填上之后市价单会付掉半个价差。
              价差只作用在<strong>吃单</strong>上;挂单那部分见下面一项。
            </span>
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="ap-trade-through">挂单成交判据</label>
            <select
              id="ap-trade-through"
              value={form.fillRequiresTradeThrough ? "through" : "touch"}
              onChange={(e) =>
                setForm((f) => ({
                  ...f,
                  fillRequiresTradeThrough: e.target.value === "through",
                }))
              }
            >
              <option value="touch">触及即成交(默认,与此前一致)</option>
              <option value="through">要求价格穿过挂单价</option>
            </select>
            <span className="paper-account-picker-hint">
              「触及即成交」相当于假设你排在该价位队列的最前面且没有竞争者。它和上面的
              价差是<strong>互补的两半</strong>:价差管吃单,这一项管挂单——只开价差的话,
              maker 双边挂单往返在返佣账户上依然是净收入。
            </span>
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
    </>
  );
}

interface LiveCreateFormState {
  name: string;
  exchange: LiveExchangeName;
  marginMode: MarginMode;
  makerFee: string;
  takerFee: string;
  /** 模拟盘半价差(基点)。空串 = 不收。 */
  spreadBps: string;
  /** 挂单要穿过挂单价才算成交。默认 false = 触及即成交(与此前一致)。 */
  fillRequiresTradeThrough: boolean;
  apiKey: string;
  apiSecret: string;
  apiPassphrase: string;
  isTestnet: boolean;
}

function emptyLiveCreateForm(): LiveCreateFormState {
  return {
    name: "",
    exchange: "gateio",
    marginMode: "cross",
    makerFee: "-0.0001",
    takerFee: "0.00075",
    // **默认留空 = 不收价差**,与这个字段加入之前完全一样。开着它会改变
    // 成交价,进而让既有模拟盘账户的历史权益曲线不再自洽——是不是要开、
    // 开多少,应当是一次有意识的选择。
    spreadBps: "",
    fillRequiresTradeThrough: false,
    apiKey: "",
    apiSecret: "",
    apiPassphrase: "",
    isTestnet: true,
  };
}

function validateLiveCreateForm(form: LiveCreateFormState): Record<string, string> {
  const errors: Record<string, string> = {};
  if (form.name.trim() === "") errors.name = "必填";
  if (form.makerFee.trim() === "" || !Number.isFinite(Number(form.makerFee))) {
    errors.makerFee = "必填,且必须是数字";
  }
  if (form.spreadBps.trim() !== "") {
    const bps = Number(form.spreadBps);
    if (!Number.isFinite(bps) || bps < 0 || bps > 1000) {
      errors.spreadBps = "必须在 0 到 1000 基点之间,留空表示不收价差";
    }
  }
  if (form.takerFee.trim() === "" || !Number.isFinite(Number(form.takerFee))) {
    errors.takerFee = "必填,且必须是数字";
  }
  if (form.apiKey.trim() === "") errors.apiKey = "必填";
  if (form.apiSecret.trim() === "") errors.apiSecret = "必填";
  // OKX 的签名需要第三个要素;另外三家没有这个字段,填了也没用。少填的话
  // 要到第一次调用交易所时才会以一个含糊的鉴权失败暴露出来,不如在这里拦。
  if (form.exchange === "okx" && form.apiPassphrase.trim() === "") {
    errors.apiPassphrase = "OKX 必填(创建 API Key 时自己设的 passphrase)";
  }
  return errors;
}

/** 单个实盘账户的"测试连接"结果——就地展示在这个账户条目下面,不用弹窗。
 * `undefined` = 还没点过,`TestConnectionOut` = 成功,`string` = 错误消息。 */
type ConnectionCheckResult = TestConnectionOut | string | undefined;

function LiveAccountSection({ onSelect }: { onSelect: (accountId: number) => void }) {
  const queryClient = useQueryClient();
  const accountsQuery = useQuery({ queryKey: ["live-accounts"], queryFn: fetchLiveAccounts });
  const [creating, setCreating] = useState(false);
  const [form, setForm] = useState<LiveCreateFormState>(emptyLiveCreateForm());
  const [checkResults, setCheckResults] = useState<Record<number, ConnectionCheckResult>>({});
  const [checkingId, setCheckingId] = useState<number | null>(null);

  const errors = validateLiveCreateForm(form);
  const isValid = Object.keys(errors).length === 0;

  const createMutation = useMutation({
    mutationFn: () =>
      createLiveAccount({
        name: form.name,
        exchange: form.exchange,
        settle_currency: "USDT",
        margin_mode: form.marginMode,
        position_mode: "one_way",
        fee_config: {
          maker_fee: form.makerFee,
          taker_fee: form.takerFee,
          liquidation_fee_rate: "0",
        },
        api_key: form.apiKey,
        api_secret: form.apiSecret,
        api_passphrase: form.exchange === "okx" ? form.apiPassphrase : null,
        is_testnet: form.isTestnet,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["live-accounts"] });
      setCreating(false);
      setForm(emptyLiveCreateForm());
    },
  });

  const accounts = accountsQuery.data ?? [];

  async function checkConnection(accountId: number) {
    setCheckingId(accountId);
    try {
      const result = await testLiveAccountConnection(accountId);
      setCheckResults((prev) => ({ ...prev, [accountId]: result }));
    } catch (err) {
      setCheckResults((prev) => ({ ...prev, [accountId]: (err as Error).message }));
    } finally {
      setCheckingId(null);
    }
  }

  return (
    <>
      <p className="live-account-warning">
        ⚠ 实盘账户会用真实 API Key 连接交易所。测试网账户不动真实资金,主网账户会。
      </p>

      {accountsQuery.isLoading && <p className="paper-account-picker-status">正在加载账户列表…</p>}
      {accountsQuery.isError && (
        <p className="paper-account-picker-status paper-account-picker-status--error">无法加载账户列表</p>
      )}

      {accounts.length > 0 && (
        <ul className="paper-account-picker-list">
          {accounts.map((account) => {
            const result = checkResults[account.id];
            return (
              <li key={account.id} className="live-account-item">
                <div className="live-account-item-row">
                  <span>
                    {account.name} · {account.exchange}
                    {account.is_testnet && <span className="live-account-badge">测试网</span>}
                    {!account.is_testnet && (
                      <span className="live-account-badge live-account-badge--mainnet">主网</span>
                    )}
                  </span>
                  <div className="live-account-item-actions">
                    <button
                      type="button"
                      disabled={checkingId === account.id}
                      onClick={() => void checkConnection(account.id)}
                    >
                      {checkingId === account.id ? "测试中…" : "测试连接"}
                    </button>
                    <button
                      type="button"
                      className="live-account-item-use"
                      onClick={() => onSelect(account.id)}
                    >
                      使用该账户
                    </button>
                  </div>
                </div>
                {result && typeof result === "string" && (
                  <p className="paper-account-picker-status paper-account-picker-status--error">{result}</p>
                )}
                {result && typeof result === "object" && (
                  <p className="paper-account-picker-status">
                    连接成功 · 余额 {money(result.total)} {result.currency}(可用 {money(result.free)})
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {!creating && (
        <button type="button" onClick={() => setCreating(true)}>
          + 新建实盘账户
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
            <label htmlFor="lap-name">账户名</label>
            <input
              id="lap-name"
              type="text"
              value={form.name}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
            />
            {errors.name && <span className="paper-account-picker-error">{errors.name}</span>}
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="lap-exchange">交易所</label>
            <select
              id="lap-exchange"
              value={form.exchange}
              onChange={(e) =>
                setForm((f) => ({ ...f, exchange: e.target.value as LiveExchangeName }))
              }
            >
              <option value="gateio">Gate.io</option>
              <option value="binance">Binance</option>
              <option value="okx">OKX</option>
              <option value="bybit">Bybit</option>
            </select>
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="lap-mode">保证金模式</label>
            <select
              id="lap-mode"
              value={form.marginMode}
              onChange={(e) => setForm((f) => ({ ...f, marginMode: e.target.value as MarginMode }))}
            >
              <option value="cross">全仓</option>
              <option value="isolated">逐仓</option>
            </select>
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="lap-maker">Maker 费率</label>
            <input
              id="lap-maker"
              type="text"
              inputMode="decimal"
              value={form.makerFee}
              onChange={(e) => setForm((f) => ({ ...f, makerFee: e.target.value }))}
            />
            {errors.makerFee && <span className="paper-account-picker-error">{errors.makerFee}</span>}
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="lap-taker">Taker 费率</label>
            <input
              id="lap-taker"
              type="text"
              inputMode="decimal"
              value={form.takerFee}
              onChange={(e) => setForm((f) => ({ ...f, takerFee: e.target.value }))}
            />
            {errors.takerFee && <span className="paper-account-picker-error">{errors.takerFee}</span>}
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="lap-api-key">API Key</label>
            <input
              id="lap-api-key"
              type="password"
              autoComplete="off"
              value={form.apiKey}
              onChange={(e) => setForm((f) => ({ ...f, apiKey: e.target.value }))}
            />
            {errors.apiKey && <span className="paper-account-picker-error">{errors.apiKey}</span>}
          </div>

          <div className="paper-account-picker-row">
            <label htmlFor="lap-api-secret">API Secret</label>
            <input
              id="lap-api-secret"
              type="password"
              autoComplete="off"
              value={form.apiSecret}
              onChange={(e) => setForm((f) => ({ ...f, apiSecret: e.target.value }))}
            />
            {errors.apiSecret && <span className="paper-account-picker-error">{errors.apiSecret}</span>}
          </div>

          {/* 只有 OKX 显示——另外三家的 API Key 压根没有这个字段,永远摆在
              那里只会让人以为自己漏填了什么。 */}
          {form.exchange === "okx" && (
            <div className="paper-account-picker-row">
              <label htmlFor="lap-api-passphrase">API Passphrase</label>
              <input
                id="lap-api-passphrase"
                type="password"
                autoComplete="off"
                value={form.apiPassphrase}
                onChange={(e) => setForm((f) => ({ ...f, apiPassphrase: e.target.value }))}
              />
              {errors.apiPassphrase && (
                <span className="paper-account-picker-error">{errors.apiPassphrase}</span>
              )}
            </div>
          )}

          <div className="paper-account-picker-row paper-account-picker-row--checkbox">
            <label htmlFor="lap-testnet">
              <input
                id="lap-testnet"
                type="checkbox"
                checked={form.isTestnet}
                onChange={(e) => setForm((f) => ({ ...f, isTestnet: e.target.checked }))}
              />{" "}
              这是测试网账户(建议先用测试网验证,再切主网)
            </label>
          </div>

          {!form.isTestnet && (
            <p className="live-account-warning live-account-warning--strong">
              ⚠ 未勾选测试网——这把 API Key 将被当作主网凭据使用。
            </p>
          )}

          <div className="paper-account-picker-actions">
            <button type="submit" disabled={!isValid || createMutation.isPending}>
              {createMutation.isPending ? "创建中…" : "创建实盘账户"}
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
    </>
  );
}

/** 模拟盘/实盘账户共用一个入口,靠 tab 切换。实盘账户从 Phase 2 起可以
 * 被选中进主交易面板——`trading_engine_factory` 会按账户的 `mode` 分发到
 * `LiveTradingEngine`(不再是 Phase 1 阶段那样套用模拟盘引擎展示假数据)。
 * 下单前的二次确认弹窗、真实资金警示横幅在 `OrderForm.tsx`/`PaperPanel.tsx`
 * 里根据 `AccountOut.mode` 判断,不在这一层做。
 */
export function AccountPicker({ onSelect }: { onSelect: (accountId: number) => void }) {
  const [tab, setTab] = useState<"paper" | "live">("paper");

  return (
    <div className="paper-account-picker">
      <div className="paper-account-picker-tabs" role="tablist" aria-label="账户类型">
        <button
          type="button"
          role="tab"
          aria-selected={tab === "paper"}
          className={tab === "paper" ? "paper-account-picker-tab paper-account-picker-tab--active" : "paper-account-picker-tab"}
          onClick={() => setTab("paper")}
        >
          模拟盘
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "live"}
          className={tab === "live" ? "paper-account-picker-tab paper-account-picker-tab--active" : "paper-account-picker-tab"}
          onClick={() => setTab("live")}
        >
          实盘
        </button>
      </div>

      {tab === "paper" && (
        <>
          <h3>模拟盘账户</h3>
          <PaperAccountSection onSelect={onSelect} />
        </>
      )}

      {tab === "live" && (
        <>
          <h3>实盘账户</h3>
          <LiveAccountSection onSelect={onSelect} />
        </>
      )}
    </div>
  );
}
