import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchInstruments, placePaperOrder, previewPaperOrder } from "../api/client";
import type { OrderSide, OrderType } from "./types";
import {
  buildOrderRequest,
  emptyOrderFormState,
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
];

export function OrderForm({
  accountId,
  onOrderPlaced,
}: {
  accountId: number;
  onOrderPlaced?: () => void;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<OrderFormState>(emptyOrderFormState());
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitResult, setSubmitResult] = useState<string | null>(null);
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
        if (isValid) submitMutation.mutate();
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

      {form.orderType === "limit" && (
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

      <button type="submit" disabled={!isValid || submitMutation.isPending}>
        {submitMutation.isPending ? "提交中…" : "下单"}
      </button>

      {submitError && <p className="paper-order-form-status paper-order-form-status--error">{submitError}</p>}
      {submitResult && <p className="paper-order-form-status paper-order-form-status--success">{submitResult}</p>}
    </form>
  );
}
