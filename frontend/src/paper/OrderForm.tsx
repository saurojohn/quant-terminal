import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchInstruments, placePaperOrder, previewPaperOrder } from "../api/client";
import type { OrderSide, OrderType } from "./types";
import {
  buildOrderRequest,
  emptyOrderFormState,
  needsLimitPrice,
  needsTriggerPrice,
  validateOrderForm,
  type OrderFormState,
} from "./orderFormValidation";
import { useDebouncedValue } from "./useDebouncedValue";
import { money, num } from "./format";
import { useInstrumentStore } from "../shell/instrumentStore";
import "./OrderForm.css";

const ORDER_TYPES: { value: OrderType; label: string }[] = [
  { value: "market", label: "市价" },
  { value: "limit", label: "限价" },
  // 条件单(实盘 Phase 5)。触发价走 `stop_price`,后端适配器把它翻译成
  // ccxt 统一层的 `stopLossPrice`/`takeProfitPrice`。
  { value: "stop_market", label: "止损市价" },
  { value: "stop_limit", label: "止损限价" },
  { value: "take_profit", label: "止盈市价" },
];

export function OrderForm({
  accountId,
  onOrderPlaced,
  isLive = false,
}: {
  accountId: number;
  onOrderPlaced?: () => void;
  /** 实盘 Phase 2——账户是实盘账户时,提交前先弹一次人工二次确认,
   * 不直接下单(计划文档:"实盘账户下单走一个新增的二次确认弹窗,这一步
   * 的确认是人工点击,不是 Phase 4 的自动化")。模拟盘账户(默认)保持
   * 原有的"填完直接提交"行为不变。 */
  isLive?: boolean;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<OrderFormState>(emptyOrderFormState());
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitResult, setSubmitResult] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const globalSelected = useInstrumentStore((s) => s.selected);

  const instrumentsQuery = useQuery({
    queryKey: ["instruments", "trading"],
    queryFn: () => fetchInstruments({ status: "trading" }),
  });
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

  // 交易所/合约列表到达后默认选中第一个,用户一进面板就有一份可预览的配置。
  useEffect(() => {
    if (exchanges.length === 0 || form.exchange !== "") return;
    setForm((f) => ({ ...f, exchange: exchanges[0] }));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在交易所列表首次到达时跑一次
  }, [exchanges]);

  useEffect(() => {
    if (symbolsForExchange.length === 0) return;
    if (symbolsForExchange.includes(form.symbol)) return;
    setForm((f) => ({ ...f, symbol: symbolsForExchange[0] }));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 交易所切换后重新选默认合约
  }, [symbolsForExchange]);

  // 顶栏选中标的变化时同步过来(Task 31 验收标准:看盘/模拟盘用同一个
  // "当前标的")——只在全局选择本身变化时触发一次,不会跟用户在这个表单
  // 里手动改选的操作打架(用户手动改表单不会反过来改全局选择)。
  useEffect(() => {
    if (globalSelected === null) return;
    setForm((f) => ({ ...f, exchange: globalSelected.exchange, symbol: globalSelected.symbol }));
  }, [globalSelected]);

  const errors = validateOrderForm(form);
  const isValid = Object.keys(errors).length === 0;

  // 打字期间不该每一下都打一次预览接口——防抖到停止输入 400ms 后再发。
  const debouncedForm = useDebouncedValue(form, 400);
  const debouncedErrors = validateOrderForm(debouncedForm);
  const previewEnabled = Object.keys(debouncedErrors).length === 0;

  const previewQuery = useQuery({
    queryKey: ["paper-order-preview", accountId, debouncedForm],
    queryFn: () => previewPaperOrder(accountId, buildOrderRequest(debouncedForm)),
    enabled: previewEnabled,
  });

  const submitMutation = useMutation({
    mutationFn: () => placePaperOrder(accountId, buildOrderRequest(form)),
    onSuccess: (result) => {
      setConfirming(false);
      setSubmitError(null);
      if (!result.accepted) {
        setSubmitResult(null);
        setSubmitError(result.rejection_message ?? "下单被拒绝");
        return;
      }
      setSubmitResult(
        result.status === "filled"
          ? `已成交:${result.fill?.qty} @ ${result.fill?.price}`
          : "已挂单,等待成交",
      );
      void queryClient.invalidateQueries({ queryKey: ["paper-account", accountId] });
      void queryClient.invalidateQueries({ queryKey: ["paper-positions", accountId] });
      void queryClient.invalidateQueries({ queryKey: ["paper-pending-orders", accountId] });
      onOrderPlaced?.();
    },
    onError: (error: Error) => {
      setConfirming(false);
      setSubmitResult(null);
      setSubmitError(error.message);
    },
  });

  if (instrumentsQuery.isLoading) {
    return <p className="paper-order-form-status">正在加载合约列表…</p>;
  }
  if (instrumentsQuery.isError) {
    return <p className="paper-order-form-status paper-order-form-status--error">无法加载合约列表</p>;
  }

  const preview = previewEnabled ? previewQuery.data : undefined;

  return (
    <form
      className="paper-order-form"
      onSubmit={(e) => {
        e.preventDefault();
        setSubmitResult(null);
        setSubmitError(null);
        if (!isValid) return;
        if (isLive) {
          setConfirming(true);
          return;
        }
        submitMutation.mutate();
      }}
    >
      <h3>下单</h3>

      <div className="paper-order-form-row">
        <label htmlFor="of-exchange">交易所</label>
        <select
          id="of-exchange"
          value={form.exchange}
          onChange={(e) => setForm((f) => ({ ...f, exchange: e.target.value, symbol: "" }))}
        >
          {exchanges.map((ex) => (
            <option key={ex} value={ex}>
              {ex}
            </option>
          ))}
        </select>
      </div>

      <div className="paper-order-form-row">
        <label htmlFor="of-symbol">合约</label>
        <select
          id="of-symbol"
          value={form.symbol}
          onChange={(e) => setForm((f) => ({ ...f, symbol: e.target.value }))}
        >
          {symbolsForExchange.map((symbol) => (
            <option key={symbol} value={symbol}>
              {symbol}
            </option>
          ))}
        </select>
        {errors.symbol && <span className="paper-order-form-error">{errors.symbol}</span>}
      </div>

      <div className="paper-order-form-row paper-order-form-side">
        <button
          type="button"
          className={form.side === "buy" ? "paper-order-form-side-btn paper-order-form-side-btn--active-buy" : "paper-order-form-side-btn"}
          onClick={() => setForm((f) => ({ ...f, side: "buy" as OrderSide }))}
        >
          买入 / 做多
        </button>
        <button
          type="button"
          className={form.side === "sell" ? "paper-order-form-side-btn paper-order-form-side-btn--active-sell" : "paper-order-form-side-btn"}
          onClick={() => setForm((f) => ({ ...f, side: "sell" as OrderSide }))}
        >
          卖出 / 做空
        </button>
      </div>

      <div className="paper-order-form-row">
        <label htmlFor="of-type">类型</label>
        <select
          id="of-type"
          value={form.orderType}
          onChange={(e) => setForm((f) => ({ ...f, orderType: e.target.value as OrderType }))}
        >
          {ORDER_TYPES.map((t) => (
            <option key={t.value} value={t.value}>
              {t.label}
            </option>
          ))}
        </select>
      </div>

      <div className="paper-order-form-row">
        <label htmlFor="of-qty">数量</label>
        <input
          id="of-qty"
          type="text"
          inputMode="decimal"
          value={form.qty}
          onChange={(e) => setForm((f) => ({ ...f, qty: e.target.value }))}
        />
        {errors.qty && <span className="paper-order-form-error">{errors.qty}</span>}
      </div>

      {needsTriggerPrice(form.orderType) && (
        <div className="paper-order-form-row">
          <label htmlFor="of-stop-price">触发价</label>
          <input
            id="of-stop-price"
            type="text"
            inputMode="decimal"
            value={form.stopPrice}
            onChange={(e) => setForm((f) => ({ ...f, stopPrice: e.target.value }))}
          />
          {errors.stopPrice && (
            <span className="paper-order-form-error">{errors.stopPrice}</span>
          )}
        </div>
      )}

      {needsLimitPrice(form.orderType) && (
        <div className="paper-order-form-row">
          <label htmlFor="of-price">限价</label>
          <input
            id="of-price"
            type="text"
            inputMode="decimal"
            value={form.price}
            onChange={(e) => setForm((f) => ({ ...f, price: e.target.value }))}
          />
          {errors.price && <span className="paper-order-form-error">{errors.price}</span>}
        </div>
      )}

      <label className="paper-order-form-checkbox">
        <input
          type="checkbox"
          checked={form.reduceOnly}
          onChange={(e) => setForm((f) => ({ ...f, reduceOnly: e.target.checked }))}
        />
        只减仓
      </label>

      <div className="paper-order-form-preview" data-testid="paper-order-preview">
        <h4>预估</h4>
        {!previewEnabled && <p className="paper-order-form-status">填写完整后自动预估…</p>}
        {previewEnabled && previewQuery.isLoading && <p className="paper-order-form-status">计算中…</p>}
        {previewEnabled && preview && !preview.accepted && (
          <p className="paper-order-form-status paper-order-form-status--error">
            {preview.rejection_message ?? "无法预估"}
          </p>
        )}
        {previewEnabled && preview?.accepted && (
          <dl className="paper-order-form-preview-grid">
            <dt>所需保证金</dt>
            <dd>{money(preview.required_margin)}</dd>
            <dt>预估强平价</dt>
            <dd>{preview.liquidation_price ? num(preview.liquidation_price, 2) : "—"}</dd>
          </dl>
        )}
      </div>

      {!confirming && (
        <button type="submit" disabled={!isValid || submitMutation.isPending}>
          {submitMutation.isPending ? "提交中…" : "下单"}
        </button>
      )}

      {confirming && (
        <div className="paper-order-form-confirm" role="alertdialog" aria-label="确认实盘下单">
          <p className="paper-order-form-confirm-warning">
            ⚠ 这是一笔实盘订单,将会用真实资金在交易所下单。
          </p>
          <dl className="paper-order-form-preview-grid">
            <dt>合约</dt>
            <dd>
              {form.exchange} · {form.symbol}
            </dd>
            <dt>方向</dt>
            <dd>{form.side === "buy" ? "买入 / 做多" : "卖出 / 做空"}</dd>
            <dt>类型</dt>
            <dd>{ORDER_TYPES.find((t) => t.value === form.orderType)?.label}</dd>
            <dt>数量</dt>
            <dd>{form.qty}</dd>
            {needsTriggerPrice(form.orderType) && (
              <>
                <dt>触发价</dt>
                <dd>{form.stopPrice}</dd>
              </>
            )}
            {needsLimitPrice(form.orderType) && (
              <>
                <dt>限价</dt>
                <dd>{form.price}</dd>
              </>
            )}
          </dl>
          <div className="paper-order-form-confirm-actions">
            <button
              type="button"
              className="paper-order-form-confirm-submit"
              disabled={submitMutation.isPending}
              onClick={() => submitMutation.mutate()}
            >
              {submitMutation.isPending ? "提交中…" : "确认下单"}
            </button>
            <button type="button" onClick={() => setConfirming(false)} disabled={submitMutation.isPending}>
              取消
            </button>
          </div>
        </div>
      )}

      {submitError && <p className="paper-order-form-status paper-order-form-status--error">{submitError}</p>}
      {submitResult && <p className="paper-order-form-status paper-order-form-status--success">{submitResult}</p>}
    </form>
  );
}
