import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createBacktest, fetchBacktest, fetchInstruments, fetchStrategies } from "../api/client";
import { ParamsForm } from "./ParamsForm";
import { defaultParamValues, validateParamValues } from "./paramFields";
import { buildRequest, emptyFormState, validateForm, type BacktestFormState } from "./formValidation";
import "./BacktestForm.css";

const INTERVALS = ["1m", "5m", "15m", "30m", "1h", "4h", "8h", "1d"] as const;

/** 提交后仍处于这两种状态时继续轮询——与后端 `BacktestStatus` 的四态对应。 */
function isInFlight(status: string): boolean {
  return status === "pending" || status === "running";
}

export function BacktestForm({ onCompleted }: { onCompleted?: (runId: number) => void }) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<BacktestFormState>(emptyFormState());
  const [submittedId, setSubmittedId] = useState<number | null>(null);

  const strategiesQuery = useQuery({ queryKey: ["strategies"], queryFn: fetchStrategies });
  const instrumentsQuery = useQuery({
    queryKey: ["instruments", "trading"],
    queryFn: () => fetchInstruments({ status: "trading" }),
  });

  const strategies = strategiesQuery.data ?? [];
  const instruments = useMemo(() => instrumentsQuery.data ?? [], [instrumentsQuery.data]);
  const exchanges = useMemo(
    () => [...new Set(instruments.map((i) => i.exchange))].sort(),
    [instruments],
  );
  const symbolsForExchange = useMemo(
    () =>
      instruments
        .filter((i) => i.exchange === form.exchange)
        .map((i) => i.symbol)
        .sort(),
    [instruments, form.exchange],
  );

  const selectedStrategy = strategies.find((s) => s.key === form.strategyKey);

  // 策略列表首次到达时,默认选中第一个并用它的 schema 填出参数默认值——
  // 用户一进页面就有一份可提交的合法配置,不必先手动挑一遍。
  useEffect(() => {
    if (strategies.length === 0 || form.strategyKey !== "") return;
    const first = strategies[0];
    setForm((f) => ({ ...f, strategyKey: first.key, strategyParams: defaultParamValues(first.params_schema) }));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在策略列表首次到达时跑一次
  }, [strategies]);

  useEffect(() => {
    if (exchanges.length === 0 || form.exchange !== "") return;
    setForm((f) => ({ ...f, exchange: exchanges[0] }));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在交易所列表首次到达时跑一次
  }, [exchanges]);

  function handleStrategyChange(key: string): void {
    const strategy = strategies.find((s) => s.key === key);
    setForm((f) => ({
      ...f,
      strategyKey: key,
      // 切换策略时参数整份重置——不同策略的字段集合不同,残留旧值毫无意义,
      // 也可能残留一个新策略压根不认识的字段名。
      strategyParams: strategy ? defaultParamValues(strategy.params_schema) : {},
    }));
  }

  function toggleSymbol(symbol: string): void {
    setForm((f) => ({
      ...f,
      symbols: f.symbols.includes(symbol)
        ? f.symbols.filter((s) => s !== symbol)
        : [...f.symbols, symbol],
    }));
  }

  // 切换交易所时清空已选合约——上一个交易所选的符号在新交易所下大概率
  // 不存在,留着会在提交时被后端当成"未知合约"拒绝,不如提交前就清掉。
  function handleExchangeChange(exchange: string): void {
    setForm((f) => ({ ...f, exchange, symbols: [] }));
  }

  const runningParamErrors = selectedStrategy
    ? validateParamValues(selectedStrategy.params_schema, form.strategyParams)
    : {};
  const formErrors = validateForm(form, runningParamErrors);
  const isValid = Object.keys(formErrors).length === 0;

  const submitMutation = useMutation({
    mutationFn: () => createBacktest(buildRequest(form)),
    onSuccess: (summary) => {
      setSubmittedId(summary.id);
      void queryClient.invalidateQueries({ queryKey: ["backtests"] });
    },
  });

  const submittedQuery = useQuery({
    queryKey: ["backtest", submittedId],
    queryFn: () => fetchBacktest(submittedId as number),
    enabled: submittedId !== null,
    refetchInterval: (query) => (query.state.data && !isInFlight(query.state.data.status) ? false : 1000),
    // TanStack Query 默认后台标签页暂停 refetchInterval(省电)——但用户提交
    // 回测后切去别的标签页等结果是完全正常的操作,进度条不该因此冻结在
    // 提交那一刻。这里用真实浏览器验证发现的:自动化标签页恰好长期处于
    // `document.visibilityState === "hidden"`,轮询在那种状态下确实停了。
    refetchIntervalInBackground: true,
  });

  useEffect(() => {
    if (submittedQuery.data?.status === "completed" && submittedId !== null) {
      onCompleted?.(submittedId);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在状态变为 completed 时触发一次回调
  }, [submittedQuery.data?.status]);

  if (strategiesQuery.isLoading || instrumentsQuery.isLoading) {
    return <p className="backtest-form-status">正在加载策略与合约列表…</p>;
  }
  if (strategiesQuery.isError || instrumentsQuery.isError) {
    return <p className="backtest-form-status backtest-form-status--error">无法加载策略或合约列表</p>;
  }

  return (
    <form
      className="backtest-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (isValid) submitMutation.mutate();
      }}
    >
      <h2>新建回测</h2>

      <div className="backtest-form-row">
        <label htmlFor="bf-strategy">策略</label>
        <select
          id="bf-strategy"
          value={form.strategyKey}
          onChange={(e) => handleStrategyChange(e.target.value)}
        >
          {strategies.map((s) => (
            <option key={s.key} value={s.key}>
              {s.display_name}
            </option>
          ))}
        </select>
      </div>
      {selectedStrategy && <p className="backtest-form-description">{selectedStrategy.description}</p>}

      {selectedStrategy && (
        <ParamsForm
          schema={selectedStrategy.params_schema}
          values={form.strategyParams}
          errors={runningParamErrors}
          onChange={(name, value) =>
            setForm((f) => ({ ...f, strategyParams: { ...f.strategyParams, [name]: value } }))
          }
        />
      )}

      <div className="backtest-form-row">
        <label htmlFor="bf-exchange">交易所</label>
        <select
          id="bf-exchange"
          value={form.exchange}
          onChange={(e) => handleExchangeChange(e.target.value)}
        >
          {exchanges.map((ex) => (
            <option key={ex} value={ex}>
              {ex}
            </option>
          ))}
        </select>
      </div>

      <fieldset className="backtest-form-symbols">
        <legend>标的池{formErrors.symbols && <span className="backtest-form-error"> — {formErrors.symbols}</span>}</legend>
        {symbolsForExchange.map((symbol) => (
          <label key={symbol} className="backtest-form-symbol-item">
            <input
              type="checkbox"
              checked={form.symbols.includes(symbol)}
              onChange={() => toggleSymbol(symbol)}
            />
            {symbol}
          </label>
        ))}
        {symbolsForExchange.length === 0 && <p>该交易所下暂无可交易合约</p>}
      </fieldset>

      <div className="backtest-form-row">
        <label htmlFor="bf-interval">K 线周期</label>
        <select
          id="bf-interval"
          value={form.interval}
          onChange={(e) => setForm((f) => ({ ...f, interval: e.target.value }))}
        >
          {INTERVALS.map((iv) => (
            <option key={iv} value={iv}>
              {iv}
            </option>
          ))}
        </select>
      </div>

      <div className="backtest-form-row">
        <label htmlFor="bf-start">起始日期</label>
        <input
          id="bf-start"
          type="date"
          value={form.startDate}
          onChange={(e) => setForm((f) => ({ ...f, startDate: e.target.value }))}
        />
        {formErrors.startDate && <span className="backtest-form-error">{formErrors.startDate}</span>}
      </div>
      <div className="backtest-form-row">
        <label htmlFor="bf-end">结束日期</label>
        <input
          id="bf-end"
          type="date"
          value={form.endDate}
          onChange={(e) => setForm((f) => ({ ...f, endDate: e.target.value }))}
        />
        {formErrors.endDate && <span className="backtest-form-error">{formErrors.endDate}</span>}
      </div>

      <div className="backtest-form-row">
        <label htmlFor="bf-capital">初始资金(USDT)</label>
        <input
          id="bf-capital"
          type="text"
          inputMode="decimal"
          value={form.initialCapital}
          onChange={(e) => setForm((f) => ({ ...f, initialCapital: e.target.value }))}
        />
        {formErrors.initialCapital && <span className="backtest-form-error">{formErrors.initialCapital}</span>}
      </div>

      <div className="backtest-form-row">
        <label htmlFor="bf-leverage">保证金杠杆</label>
        <input
          id="bf-leverage"
          type="number"
          step="1"
          min="1"
          value={form.leverage}
          onChange={(e) => setForm((f) => ({ ...f, leverage: e.target.value }))}
        />
        {formErrors.leverage && <span className="backtest-form-error">{formErrors.leverage}</span>}
      </div>

      <fieldset className="backtest-form-fees">
        <legend>手续费与滑点</legend>
        <div className="backtest-form-row">
          <label htmlFor="bf-maker">Maker 费率</label>
          <input
            id="bf-maker"
            type="text"
            inputMode="decimal"
            placeholder="如 -0.0001"
            value={form.makerFee}
            onChange={(e) => setForm((f) => ({ ...f, makerFee: e.target.value }))}
          />
          {formErrors.makerFee && <span className="backtest-form-error">{formErrors.makerFee}</span>}
        </div>
        <div className="backtest-form-row">
          <label htmlFor="bf-taker">Taker 费率</label>
          <input
            id="bf-taker"
            type="text"
            inputMode="decimal"
            placeholder="如 0.00075"
            value={form.takerFee}
            onChange={(e) => setForm((f) => ({ ...f, takerFee: e.target.value }))}
          />
          {formErrors.takerFee && <span className="backtest-form-error">{formErrors.takerFee}</span>}
        </div>
        <div className="backtest-form-row">
          <label htmlFor="bf-slippage">滑点(bps)</label>
          <input
            id="bf-slippage"
            type="text"
            inputMode="decimal"
            value={form.slippageBps}
            onChange={(e) => setForm((f) => ({ ...f, slippageBps: e.target.value }))}
          />
        </div>
      </fieldset>

      <button type="submit" disabled={!isValid || submitMutation.isPending}>
        {submitMutation.isPending ? "提交中…" : "开始回测"}
      </button>

      {submitMutation.isError && (
        <p className="backtest-form-status backtest-form-status--error">
          提交失败:{(submitMutation.error as Error).message}
        </p>
      )}

      {submittedId !== null && (
        <div className="backtest-form-progress" data-testid="backtest-progress">
          <p>
            回测 #{submittedId}:{submittedQuery.data?.status ?? "提交中"}
            {submittedQuery.data && isInFlight(submittedQuery.data.status) && (
              <> ({submittedQuery.data.progress_pct}%)</>
            )}
          </p>
          {submittedQuery.data?.status === "failed" && (
            <pre className="backtest-form-error-detail">{submittedQuery.data.error}</pre>
          )}
        </div>
      )}
    </form>
  );
}
