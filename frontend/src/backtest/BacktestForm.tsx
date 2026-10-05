import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createBacktest,
  createSweep,
  fetchBacktest,
  fetchInstruments,
  fetchStrategies,
} from "../api/client";
import { ParamsForm } from "./ParamsForm";
import { defaultParamValues, validateParamValues } from "./paramFields";
import {
  buildRequest,
  buildSweepRequest,
  emptyFormState,
  validateForm,
  type BacktestFormState,
} from "./formValidation";
import {
  MAX_SWEEP_POINTS,
  COST_AXES,
  isSweepable,
  summarizeCostGrid,
  MAX_SWEEP_WINDOWS,
  summarizeGrid,
  type CostGridDraft,
  validateGrid,
  type GridDraft,
} from "./sweepGrid";
import "./BacktestForm.css";

const INTERVALS = ["1m", "5m", "15m", "30m", "1h", "4h", "8h", "1d"] as const;

/** 提交后仍处于这两种状态时继续轮询——与后端 `BacktestStatus` 的四态对应。 */
function isInFlight(status: string): boolean {
  return status === "pending" || status === "running";
}

export function BacktestForm({
  onCompleted,
  onSweepCreated,
}: {
  onCompleted?: (runId: number) => void;
  onSweepCreated?: (sweepId: number) => void;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<BacktestFormState>(emptyFormState());
  const [submittedId, setSubmittedId] = useState<number | null>(null);
  // 扫描模式与单次回测共用同一份配置表单——除了被扫的参数,一次扫描的其余
  // 配置必须完全一致,拆成两个表单只会带来两套需要同步的校验。
  const [sweepMode, setSweepMode] = useState(false);
  const [sweepName, setSweepName] = useState("");
  const [gridDraft, setGridDraft] = useState<GridDraft>({});
  const [costDraft, setCostDraft] = useState<CostGridDraft>({});
  // 存成字符串而不是数字:输入框清空时 Number("") 是 0,存数字会让光标一
  // 退格就跳成 0 而不是空。
  const [windowDraft, setWindowDraft] = useState("1");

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

  const gridSummary = summarizeGrid(gridDraft, selectedStrategy?.params_schema ?? {});
  const costSummary = summarizeCostGrid(costDraft);
  const windowCount = Number(windowDraft) || 1;
  const gridError = validateGrid(gridSummary, costSummary, windowCount);
  const sweepNameError = sweepName.trim() === "" ? "请给这次扫描起个名字" : null;
  const isValid =
    Object.keys(formErrors).length === 0 &&
    (!sweepMode || (gridError === null && sweepNameError === null));

  const submitMutation = useMutation({
    mutationFn: () => createBacktest(buildRequest(form)),
    onSuccess: (summary) => {
      setSubmittedId(summary.id);
      void queryClient.invalidateQueries({ queryKey: ["backtests"] });
    },
  });

  const sweepMutation = useMutation({
    mutationFn: () => createSweep(
        buildSweepRequest(form, sweepName.trim(), gridSummary.grid, costSummary.grid, windowCount),
      ),
    onSuccess: (summary) => {
      void queryClient.invalidateQueries({ queryKey: ["sweeps"] });
      // 扫描没有"提交后在这里看进度"这一步——几十个点的进度只有在扫描结果
      // 表里才读得懂,直接跳过去。
      onSweepCreated?.(summary.id);
    },
  });

  // 切换策略时把网格一起清掉:不同策略的参数名不同,残留的取值会挂在一个
  // 新策略根本不认识的参数上,提交时才被后端拒绝。
  function handleStrategyChangeWithGrid(key: string): void {
    handleStrategyChange(key);
    setGridDraft({});
  }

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
        if (!isValid) return;
        if (sweepMode) sweepMutation.mutate();
        else submitMutation.mutate();
      }}
    >
      <h2>{sweepMode ? "参数扫描" : "新建回测"}</h2>

      <div className="backtest-form-row">
        <label htmlFor="bf-mode">模式</label>
        <select
          id="bf-mode"
          value={sweepMode ? "sweep" : "single"}
          onChange={(e) => setSweepMode(e.target.value === "sweep")}
        >
          <option value="single">单次回测</option>
          <option value="sweep">参数扫描</option>
        </select>
      </div>

      <div className="backtest-form-row">
        <label htmlFor="bf-strategy">策略</label>
        <select
          id="bf-strategy"
          value={form.strategyKey}
          onChange={(e) => handleStrategyChangeWithGrid(e.target.value)}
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

      {sweepMode && selectedStrategy && (
        <fieldset className="backtest-form-grid">
          <legend>扫描网格</legend>
          <p className="backtest-form-grid-hint">
            填了取值的参数会被逐一试过(逗号分隔),留空的沿用上面的固定值。
            展开出的每个组合都是一次完整回测,最多 {MAX_SWEEP_POINTS} 个。
          </p>

          <div className="backtest-form-row">
            <label htmlFor="bf-sweep-name">扫描名称</label>
            <input
              id="bf-sweep-name"
              type="text"
              value={sweepName}
              onChange={(e) => setSweepName(e.target.value)}
            />
            {sweepNameError && <span className="backtest-form-error">{sweepNameError}</span>}
          </div>

          {Object.entries(selectedStrategy.params_schema)
            // bool/weighting 只有两三个取值,"扫"它等于跑两次,直接建两个回测
            // 更直白——列出来只会多几个无人填写的输入框。
            .filter(([, field]) => isSweepable(field))
            .map(([name, field]) => (
              <div className="backtest-form-row" key={name}>
                {/* 标签带上"取值"以区别于上方 ParamsForm 里同名的固定值输入框
                    ——同一页面上两个都叫 `top_n` 的控件对读屏和测试都是歧义。 */}
                <label htmlFor={`bf-grid-${name}`}>{name} 取值</label>
                <input
                  id={`bf-grid-${name}`}
                  type="text"
                  placeholder={
                    field.type === "period" ? "如 4h, 1d, 1w" : `如 ${field.default}, 10, 20`
                  }
                  value={gridDraft[name] ?? ""}
                  onChange={(e) =>
                    setGridDraft((g) => ({ ...g, [name]: e.target.value }))
                  }
                />
                {gridSummary.errors[name] && (
                  <span className="backtest-form-error">{gridSummary.errors[name]}</span>
                )}
              </div>
            ))}

          {/* **"5bp 变 20bp,结论会不会翻转"此前只能手建 N 个回测去问。**
              真实滑点是这个系统里唯一一个用户自己也不确定的输入——既然这个
              数注定不确定,研究流程里就该有一步是"在一段区间上都试一遍,
              看结论在哪一档翻转",而不是挑一个数跑一次然后当真。 */}
          <p className="backtest-form-grid-hint">
            成本轴(可选):填了就与上面的参数网格做笛卡尔积。高换手策略的夏普
            对成本几乎是线性衰减的,5bp 到 20bp 完全可能把结论打翻。
          </p>
          {COST_AXES.map((axis) => (
            <div className="backtest-form-row" key={axis.key}>
              <label htmlFor={`bf-cost-${axis.key}`}>{axis.label} 取值</label>
              <input
                id={`bf-cost-${axis.key}`}
                type="text"
                placeholder={axis.placeholder}
                value={costDraft[axis.key] ?? ""}
                onChange={(e) =>
                  setCostDraft((g) => ({ ...g, [axis.key]: e.target.value }))
                }
              />
              {costSummary.errors[axis.key] && (
                <span className="backtest-form-error">{costSummary.errors[axis.key]}</span>
              )}
            </div>
          ))}

          <div className="backtest-form-row">
            <label htmlFor="bf-window-count">样本外窗口数</label>
            <input
              id="bf-window-count"
              type="number"
              min={1}
              max={MAX_SWEEP_WINDOWS}
              value={windowDraft}
              onChange={(e) => setWindowDraft(e.target.value)}
            />
            <span className="backtest-form-hint">
              把区间等分成几段互不重叠的窗口,每段单独跑一次。
              <strong>问的不是"最高的夏普是多少",是"最差的那一段是多少"</strong>
              ——在一整段历史上挑出来的冠军,最可能只是最会背这段历史的那一个。
              1 = 整段跑一次。
            </span>
          </div>

          <p
            className={
              gridError === null
                ? "backtest-form-grid-count"
                : "backtest-form-grid-count backtest-form-error"
            }
            data-testid="sweep-combination-count"
          >
            {gridError ??
              `将展开成 ${gridSummary.combinations * costSummary.combinations * windowCount} 次回测` +
                (costSummary.combinations > 1 || windowCount > 1
                  ? `(${gridSummary.combinations} 个参数组合` +
                    (costSummary.combinations > 1 ? ` × ${costSummary.combinations} 个成本档` : "") +
                    (windowCount > 1 ? ` × ${windowCount} 段样本外窗口` : "") +
                    ")"
                  : "")}
          </p>
        </fieldset>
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
            placeholder="如 5 = 万分之五;填 0 表示假设零滑点"
            value={form.slippageBps}
            onChange={(e) => setForm((f) => ({ ...f, slippageBps: e.target.value }))}
          />
          {formErrors.slippageBps && (
            <span className="backtest-form-error">{formErrors.slippageBps}</span>
          )}
          {/* **0 是一个假设,不是一个中性的默认值。** 它此前是这个表单里
              唯一不校验、还预填了 0 的执行成本字段——手续费填错会被硬拒,
              滑点填 0 却一路绿灯。选了 0 就当面说清楚它意味着什么。 */}
          {form.slippageBps.trim() === "0" && (
            <span className="backtest-form-warning" data-testid="zero-slippage-warning">
              零滑点意味着假设每笔都按理想价格成交。换手越高的策略,回测收益
              因此偏高得越多——结果页的「数据降级记录」里会留下这一条。
            </span>
          )}
        </div>
        <div className="backtest-form-row">
          <label htmlFor="bf-impact">冲击成本(bps)</label>
          <input
            id="bf-impact"
            type="text"
            inputMode="decimal"
            placeholder="一笔吃掉整根 bar 全部成交额要付多少 bps;0 = 不建模"
            value={form.impactBps}
            onChange={(e) => setForm((f) => ({ ...f, impactBps: e.target.value }))}
          />
          {formErrors.impactBps && (
            <span className="backtest-form-error">{formErrors.impactBps}</span>
          )}
          {/* **固定滑点不等于把执行成本考虑进去了。** 它对 BTC 和对一个
              日成交额只有几千美元的小票收同样的钱,而后者才是真正会把回测
              收益吃光的地方。填了滑点的人多半以为自己已经保守了。 */}
          {form.impactBps.trim() === "0" && form.slippageBps.trim() !== "0" && (
            <span className="backtest-form-warning" data-testid="zero-impact-warning">
              上面那个滑点与下单量无关——同一笔单在 BTC 和在冷门小票上收一样多。
              实测本库 1h 成交额中位数最高与最低的标的差五个数量级。
            </span>
          )}
        </div>
        {/* **只在真的会挂单时才显示。** 不挂单的回测里根本没有"挂单成交"
            这回事,摆一个与它无关的开关只会让人以为自己漏配了什么。 */}
        {Number(form.limitRestingBars) > 0 && (
          <div className="backtest-form-row">
            <label htmlFor="bf-trade-through">挂单成交判据</label>
            <select
              id="bf-trade-through"
              value={form.fillRequiresTradeThrough ? "through" : "touch"}
              onChange={(e) =>
                setForm((f) => ({ ...f, fillRequiresTradeThrough: e.target.value === "through" }))
              }
            >
              <option value="touch">触及即成交(默认,与此前一致)</option>
              <option value="through">要求价格穿过挂单价</option>
            </select>
            {!form.fillRequiresTradeThrough && (
              <span className="backtest-form-warning" data-testid="touch-fill-warning">
                「触及即成交」相当于假设你排在该价位队列的最前面且没有竞争者。现实里
                通常要价格<strong>穿过</strong>你的挂单价才轮得到,而穿过意味着行情正往
                对你不利的方向走。结果页的「数据降级记录」里会留下这一条。
              </span>
            )}
          </div>
        )}

        <div className="backtest-form-row">
          <label htmlFor="bf-resting">挂单可挂几根 bar</label>
          <input
            id="bf-resting"
            type="text"
            inputMode="numeric"
            value={form.limitRestingBars}
            onChange={(e) => setForm((f) => ({ ...f, limitRestingBars: e.target.value }))}
          />
          {formErrors.limitRestingBars && (
            <span className="backtest-form-error">{formErrors.limitRestingBars}</span>
          )}
          {/* 策略参数里开了挂单调仓、这里却留着 0,回测会显示"从来没交易过"
              ——一个看起来像"这个策略不行"的结果,实际是执行环境没配对。 */}
          <span className="backtest-form-hint">
            0 = 限价单在下一根开盘价上不成交就撤掉(默认,与挂单调仓上线之前一致)。
            <strong>策略参数里填了「挂单调仓偏移」就必须把这里设成大于 0</strong>,
            否则挂单永远来不及成交,回测会显示成从来没交易过。
          </span>
        </div>
      </fieldset>

      <button
        type="submit"
        disabled={!isValid || submitMutation.isPending || sweepMutation.isPending}
      >
        {sweepMode
          ? sweepMutation.isPending
            ? "提交中…"
            : `开始扫描(${gridSummary.combinations} 次回测)`
          : submitMutation.isPending
            ? "提交中…"
            : "开始回测"}
      </button>

      {(submitMutation.isError || sweepMutation.isError) && (
        <p className="backtest-form-status backtest-form-status--error">
          提交失败:
          {((submitMutation.error ?? sweepMutation.error) as Error).message}
        </p>
      )}

      {!sweepMode && submittedId !== null && (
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
