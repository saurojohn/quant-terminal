import type {
  FundingRate,
  FundingStatus,
  Instrument,
  Kline,
  OpenInterest,
  OpenInterestStatus,
  SymbolKlinesOut,
} from "../market/types";
import type {
  BacktestCreate,
  BacktestDetailOut,
  BacktestSummaryOut,
  StrategyOut,
  SweepCreate,
  SweepDetailOut,
  SweepSummaryOut,
} from "../backtest/types";
import type {
  AccountCreate,
  AccountEquityPointOut,
  AttentionOrderOut,
  AttributionOut,
  AccountOut,
  AutoTradeConfigIn,
  AutoTradeConfigOut,
  AutoTradeRunOut,
  FillOut,
  FundingPaymentOut,
  LeverageChangeIn,
  LeverageChangeOut,
  LiveAccountCreate,
  LiveAccountOut,
  OrderCreate,
  OrderOut,
  OrderPreviewOut,
  EmergencyCloseAllOut,
  EmergencyStopAllOut,
  PendingOrderOut,
  PositionOut,
  ComparisonOut,
  ReconciliationBreakOut,
  ThresholdPreviewOut,
  TestConnectionOut,
} from "../paper/types";
import type {
  UniverseCreate,
  UniverseDetailOut,
  UniverseMembershipUpdate,
  UniverseOut,
  UniversePatch,
  UniverseSnapshotOut,
} from "../universe/types";
import type { FactorOut, ScreenerRequest, ScreenerResponse } from "../screener/types";
import type { FactorEvalRequest, FactorEvalResponse } from "../factor/types";
import type {
  HyperparamNamesOut,
  MLAlgorithm,
  MLModelCreate,
  MLModelDetailOut,
  MLModelSummaryOut,
  MLSweepDetailOut,
  MLSweepCreate,
  MLSweepSummaryOut,
} from "../models/types";
import type { AuthModeOut, TokenResponse, UserOut } from "../auth/types";
import { useAuthStore } from "../auth/authStore";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";

/** 单用户模式下没有 token,这里返回的空对象直接展开进 `headers` 就是
 * 什么都不加——`get_current_user` 在单用户模式下压根不看这个请求头
 * (见 app/auth/dependencies.py),前端也不需要区分"有没有 token"两条
 * 代码路径。
 */
function authHeaders(): Record<string, string> {
  const token = useAuthStore.getState().token;
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** 401 只有一种含义:当前 token 不可信(缺失/过期/伪造)——清掉本地 token,
 * `App.tsx` 订阅同一份 store,`token` 变 `null` 会自动切回登录页,不需要
 * 每个调用点各自处理"该不该跳登录页"。单用户模式下 `get_current_user`
 * 不会返回 401,这段代码路径天然不会被触发。
 */
function handleUnauthorized(status: number): void {
  if (status === 401) useAuthStore.getState().clear();
}

/** 携带 HTTP 状态码的请求错误——调用方有时需要按状态区分处理(比如
 * 404"账户不是我的"该默默回退,422"实盘凭据无效"该把消息展示出来),
 * 光有 `Error.message` 分不出这两种情况。 */
export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export interface HealthResponse {
  status: "ok" | "degraded";
  db: boolean;
  redis: boolean;
}

export async function fetchHealth(): Promise<HealthResponse> {
  const response = await fetch(`${API_BASE_URL}/health`);
  if (!response.ok) {
    throw new Error(`健康检查请求失败: ${response.status}`);
  }
  return response.json() as Promise<HealthResponse>;
}

async function getJSON<T>(path: string, params: Record<string, string | number> = {}): Promise<T> {
  const url = new URL(`${API_BASE_URL}${path}`);
  for (const [key, value] of Object.entries(params)) {
    url.searchParams.set(key, String(value));
  }
  const response = await fetch(url, { headers: authHeaders() });
  if (!response.ok) {
    handleUnauthorized(response.status);
    const body = await response.json().catch(() => null);
    throw new ApiError(body?.detail ?? `请求失败: ${response.status}`, response.status);
  }
  return response.json() as Promise<T>;
}

export function fetchInstruments(params: { status?: string; exchange?: string } = {}) {
  return getJSON<Instrument[]>(
    "/api/instruments",
    Object.fromEntries(Object.entries(params).filter(([, v]) => v !== undefined)) as Record<
      string,
      string
    >,
  );
}

export function fetchKlines(
  exchange: string,
  symbol: string,
  interval: string,
  limit: number,
  opts: { start?: string; end?: string } = {},
): Promise<Kline[]> {
  const params: Record<string, string | number> = { exchange, symbol, interval, limit };
  if (opts.start !== undefined) params.start = opts.start;
  if (opts.end !== undefined) params.end = opts.end;
  return getJSON<Kline[]>("/api/klines", params);
}

export function fetchFundingStatus(exchange: string, symbol: string): Promise<FundingStatus> {
  return getJSON<FundingStatus>("/api/funding-status", { exchange, symbol });
}

export function fetchFundingRates(
  exchange: string,
  symbol: string,
  limit: number,
): Promise<FundingRate[]> {
  return getJSON<FundingRate[]>("/api/funding-rates", { exchange, symbol, limit });
}

export function fetchOpenInterest(
  exchange: string,
  symbol: string,
): Promise<OpenInterest | null> {
  return getJSON<OpenInterest | null>("/api/open-interest", { exchange, symbol });
}

export function fetchOpenInterestHistory(
  exchange: string,
  symbol: string,
  limit: number,
): Promise<OpenInterest[]> {
  return getJSON<OpenInterest[]>("/api/open-interest-history", { exchange, symbol, limit });
}

/** `fetchFundingStatus`/`fetchOpenInterest` 的批量版本——行情列表页
 * (`MarketList.tsx`)曾经对页面上每个合约都各发一次请求轮询这两项数据,
 * Gate.io 一家 889 个线性永续意味着每 30 秒上千次请求。这两个函数一次
 * 请求覆盖任意多个合约,对应后端的批量端点。
 */
/** `/klines` 的批量版本:一次拿回多个合约各自最近 `limit` 根。
 *
 * 行情列表页此前对每个合约各发一次(`useQueries` 扇出)。实测 21 个合约、
 * 按浏览器每源 6 条并发连接模拟:逐个请求 561–719ms,一次批量 96–109ms。 */
export function fetchKlinesBatch(
  instruments: { exchange: string; symbol: string }[],
  interval: string,
  limit: number,
): Promise<SymbolKlinesOut[]> {
  return postJSON<SymbolKlinesOut[]>("/api/klines/batch", { instruments, interval, limit });
}

export function fetchFundingStatusBatch(
  instruments: { exchange: string; symbol: string }[],
): Promise<FundingStatus[]> {
  return postJSON<FundingStatus[]>("/api/funding-status/batch", { instruments });
}

export function fetchOpenInterestBatch(
  instruments: { exchange: string; symbol: string }[],
): Promise<OpenInterestStatus[]> {
  return postJSON<OpenInterestStatus[]>("/api/open-interest/batch", { instruments });
}

async function postJSON<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    handleUnauthorized(response.status);
    const problem = await response.json().catch(() => null);
    // FastAPI 校验失败(422)时 detail 是"字段路径 + 消息"的数组,不是字符串;
    // 提交阶段的校验错误(未知策略、未知合约等)是字符串。两种都要能显示。
    const detail = Array.isArray(problem?.detail)
      ? problem.detail.map((d: { msg?: string }) => d.msg).join("; ")
      : (problem?.detail ?? `请求失败: ${response.status}`);
    throw new Error(detail);
  }
  return response.json() as Promise<T>;
}

export function fetchStrategies(): Promise<StrategyOut[]> {
  return getJSON<StrategyOut[]>("/api/strategies");
}

export function createBacktest(body: BacktestCreate): Promise<BacktestSummaryOut> {
  return postJSON<BacktestSummaryOut>("/api/backtests", body);
}

export function fetchBacktest(id: number): Promise<BacktestDetailOut> {
  return getJSON<BacktestDetailOut>(`/api/backtests/${id}`);
}

export function fetchBacktests(): Promise<BacktestSummaryOut[]> {
  return getJSON<BacktestSummaryOut[]>("/api/backtests");
}

export function fetchOrdersNeedingAttention(accountId: number): Promise<AttentionOrderOut[]> {
  return getJSON<AttentionOrderOut[]>(`/api/paper/accounts/${accountId}/orders/attention`);
}

export function fetchEquityHistory(
  accountId: number,
  days = 30,
): Promise<AccountEquityPointOut[]> {
  return getJSON<AccountEquityPointOut[]>(
    `/api/paper/accounts/${accountId}/equity-history`,
    { days },
  );
}

export function fetchAttribution(accountId: number, days = 30): Promise<AttributionOut> {
  return getJSON<AttributionOut>(`/api/paper/accounts/${accountId}/attribution`, { days });
}

export function emergencyStopAll(): Promise<EmergencyStopAllOut> {
  return postJSON<EmergencyStopAllOut>("/api/emergency/stop-all", {});
}

export function emergencyCloseAll(accountId: number): Promise<EmergencyCloseAllOut> {
  // confirm 是后端要求的最后一道闸——一个误发的 POST 不该能平掉一个账户。
  return postJSON<EmergencyCloseAllOut>(
    `/api/emergency/accounts/${accountId}/close-all`,
    { confirm: "CLOSE" },
  );
}

export function createSweep(body: SweepCreate): Promise<SweepSummaryOut> {
  return postJSON<SweepSummaryOut>("/api/backtest-sweeps", body);
}

export function fetchSweeps(): Promise<SweepSummaryOut[]> {
  return getJSON<SweepSummaryOut[]>("/api/backtest-sweeps");
}

export function fetchSweep(id: number): Promise<SweepDetailOut> {
  return getJSON<SweepDetailOut>(`/api/backtest-sweeps/${id}`);
}

/** WS 端点地址。`http(s)` → `ws(s)` 的替换只做一次,集中在这里,
 * 避免各个调用点各自拼一遍容易拼错的协议前缀。 */
export function marketWebSocketUrl(): string {
  const base = `${API_BASE_URL.replace(/^http/, "ws")}/ws/market`;
  // 与 `paperAccountWebSocketUrl` 同一套 `?token=` 约定(浏览器原生
  // WebSocket 不能带自定义请求头)。行情数据本身是公开的,这里要鉴权
  // 不是为了保密,是因为这条连接会在服务端维持一份订阅集合——不鉴权
  // 就等于把一个有状态的资源开放给任何能触达端口的人(见后端
  // `app/api/ws.py::MAX_SUBSCRIPTIONS_PER_CONNECTION` 的说明)。
  // 单用户模式下没有 token,不拼这个参数,后端也不会检查它。
  const token = useAuthStore.getState().token;
  return token ? `${base}?token=${encodeURIComponent(token)}` : base;
}

async function patchJSON<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    handleUnauthorized(response.status);
    const problem = await response.json().catch(() => null);
    throw new Error(problem?.detail ?? `请求失败: ${response.status}`);
  }
  return response.json() as Promise<T>;
}

async function deleteJSON<T>(path: string): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, { method: "DELETE", headers: authHeaders() });
  if (!response.ok) {
    handleUnauthorized(response.status);
    const problem = await response.json().catch(() => null);
    throw new Error(problem?.detail ?? `请求失败: ${response.status}`);
  }
  return response.json() as Promise<T>;
}

/** 给返回 204 No Content 的 DELETE 端点用——`deleteJSON` 对空响应体调用
 * `.json()` 会直接抛错,两者不能共用一个实现。 */
async function deleteVoid(path: string): Promise<void> {
  const response = await fetch(`${API_BASE_URL}${path}`, { method: "DELETE", headers: authHeaders() });
  if (!response.ok) {
    handleUnauthorized(response.status);
    const problem = await response.json().catch(() => null);
    throw new Error(problem?.detail ?? `请求失败: ${response.status}`);
  }
}

async function putJSON<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    handleUnauthorized(response.status);
    const problem = await response.json().catch(() => null);
    throw new Error(problem?.detail ?? `请求失败: ${response.status}`);
  }
  return response.json() as Promise<T>;
}

// --- 模拟盘(Task 24 API / Task 25 UI) ---

export function createPaperAccount(body: AccountCreate): Promise<AccountOut> {
  return postJSON<AccountOut>("/api/paper/accounts", body);
}

export function fetchPaperAccounts(): Promise<AccountOut[]> {
  return getJSON<AccountOut[]>("/api/paper/accounts");
}

// --- 实盘账户(实盘 Phase 1) ---

export function createLiveAccount(body: LiveAccountCreate): Promise<LiveAccountOut> {
  return postJSON<LiveAccountOut>("/api/live-accounts", body);
}

export function fetchLiveAccounts(): Promise<LiveAccountOut[]> {
  return getJSON<LiveAccountOut[]>("/api/live-accounts");
}

export function testLiveAccountConnection(accountId: number): Promise<TestConnectionOut> {
  return postJSON<TestConnectionOut>(`/api/live-accounts/${accountId}/test-connection`, {});
}

export function fetchPaperAccount(accountId: number): Promise<AccountOut> {
  return getJSON<AccountOut>(`/api/paper/accounts/${accountId}`);
}

export function previewPaperOrder(accountId: number, body: OrderCreate): Promise<OrderPreviewOut> {
  return postJSON<OrderPreviewOut>(`/api/paper/accounts/${accountId}/orders/preview`, body);
}

export function placePaperOrder(accountId: number, body: OrderCreate): Promise<OrderOut> {
  return postJSON<OrderOut>(`/api/paper/accounts/${accountId}/orders`, body);
}

export function cancelPaperOrder(accountId: number, orderId: number): Promise<{ cancelled: boolean }> {
  return deleteJSON<{ cancelled: boolean }>(`/api/paper/accounts/${accountId}/orders/${orderId}`);
}

export function changePaperLeverage(
  accountId: number,
  body: LeverageChangeIn,
): Promise<LeverageChangeOut> {
  return patchJSON<LeverageChangeOut>(`/api/paper/accounts/${accountId}/leverage`, body);
}

export function fetchPaperPositions(accountId: number): Promise<PositionOut[]> {
  return getJSON<PositionOut[]>(`/api/paper/accounts/${accountId}/positions`);
}

export function fetchPaperPendingOrders(accountId: number): Promise<PendingOrderOut[]> {
  return getJSON<PendingOrderOut[]>(`/api/paper/accounts/${accountId}/orders`);
}

export function fetchPaperFills(
  accountId: number,
  params: { days?: number; limit?: number } = {},
): Promise<FillOut[]> {
  return getJSON<FillOut[]>(`/api/paper/accounts/${accountId}/fills`, {
    ...(params.days === undefined ? {} : { days: params.days }),
    ...(params.limit === undefined ? {} : { limit: params.limit }),
  });
}

export function fetchPaperFunding(accountId: number): Promise<FundingPaymentOut[]> {
  return getJSON<FundingPaymentOut[]>(`/api/paper/accounts/${accountId}/funding`);
}

// --- 自动调仓(Phase D) ---

export function upsertAutoTradeConfig(accountId: number, body: AutoTradeConfigIn): Promise<AutoTradeConfigOut> {
  return putJSON<AutoTradeConfigOut>(`/api/paper/accounts/${accountId}/auto-trade`, body);
}

export function fetchAutoTradeConfig(accountId: number): Promise<AutoTradeConfigOut> {
  return getJSON<AutoTradeConfigOut>(`/api/paper/accounts/${accountId}/auto-trade`);
}

export function deleteAutoTradeConfig(accountId: number): Promise<void> {
  return deleteVoid(`/api/paper/accounts/${accountId}/auto-trade`);
}

export function resetAutoTradeKillSwitch(accountId: number): Promise<AutoTradeConfigOut> {
  return postJSON<AutoTradeConfigOut>(`/api/paper/accounts/${accountId}/auto-trade/reset-kill-switch`, {});
}

export function fetchAutoTradeRuns(accountId: number): Promise<AutoTradeRunOut[]> {
  return getJSON<AutoTradeRunOut[]>(`/api/paper/accounts/${accountId}/auto-trade/runs`);
}

export function fetchReconciliationBreaks(
  accountId: number,
  openOnly = false,
): Promise<ReconciliationBreakOut[]> {
  return getJSON<ReconciliationBreakOut[]>(
    `/api/paper/accounts/${accountId}/reconciliation/breaks`,
    openOnly ? { open_only: "true" } : {},
  );
}

export function acknowledgeReconciliationBreak(
  accountId: number,
  breakId: number,
  note: string,
): Promise<ReconciliationBreakOut> {
  return postJSON<ReconciliationBreakOut>(
    `/api/paper/accounts/${accountId}/reconciliation/breaks/${breakId}/acknowledge`,
    { note },
  );
}

export function fetchBacktestComparison(
  accountId: number,
  runId: number,
): Promise<ComparisonOut> {
  return getJSON<ComparisonOut>(`/api/paper/accounts/${accountId}/vs-backtest/${runId}`);
}

export function fetchMLSweeps(): Promise<MLSweepSummaryOut[]> {
  return getJSON<MLSweepSummaryOut[]>("/api/ml-sweeps");
}

export function fetchMLSweep(sweepId: number): Promise<MLSweepDetailOut> {
  return getJSON<MLSweepDetailOut>(`/api/ml-sweeps/${sweepId}`);
}

export function fetchThresholdPreview(accountId: number): Promise<ThresholdPreviewOut> {
  return getJSON<ThresholdPreviewOut>(
    `/api/paper/accounts/${accountId}/auto-trade/threshold-preview`,
  );
}

export function paperAccountWebSocketUrl(accountId: number): string {
  const base = `${API_BASE_URL.replace(/^http/, "ws")}/ws/paper/${accountId}`;
  // 浏览器原生 WebSocket 不支持自定义请求头,鉴权凭证只能走查询参数
  // ——与后端 `app/api/ws.py::paper_account_stream` 的 `?token=` 约定对应。
  // 单用户模式下没有 token,不拼这个参数,后端也不会检查它。
  const token = useAuthStore.getState().token;
  return token ? `${base}?token=${encodeURIComponent(token)}` : base;
}

// --- 标的池管理(Task 26 API / Task 30a UI) ---

export function createUniverse(body: UniverseCreate): Promise<UniverseDetailOut> {
  return postJSON<UniverseDetailOut>("/api/universes", body);
}

export function fetchUniverses(): Promise<UniverseOut[]> {
  return getJSON<UniverseOut[]>("/api/universes");
}

export function fetchUniverse(universeId: number): Promise<UniverseDetailOut> {
  return getJSON<UniverseDetailOut>(`/api/universes/${universeId}`);
}

export function patchUniverse(universeId: number, body: UniversePatch): Promise<UniverseOut> {
  return patchJSON<UniverseOut>(`/api/universes/${universeId}`, body);
}

export function deleteUniverse(universeId: number): Promise<void> {
  return deleteVoid(`/api/universes/${universeId}`);
}

export function updateUniverseMembership(
  universeId: number,
  body: UniverseMembershipUpdate,
): Promise<UniverseSnapshotOut> {
  return putJSON<UniverseSnapshotOut>(`/api/universes/${universeId}/membership`, body);
}

export function fetchUniverseSnapshots(universeId: number): Promise<UniverseSnapshotOut[]> {
  return getJSON<UniverseSnapshotOut[]>(`/api/universes/${universeId}/snapshots`);
}

export function fetchUniverseSymbolsAt(universeId: number, ts: string): Promise<UniverseSnapshotOut> {
  return getJSON<UniverseSnapshotOut>(`/api/universes/${universeId}/symbols-at`, { ts });
}

// --- 选股与因子(Task 29 API / Task 30b UI) ---

export function fetchFactors(): Promise<FactorOut[]> {
  return getJSON<FactorOut[]>("/api/factors");
}

export function runScreener(body: ScreenerRequest): Promise<ScreenerResponse> {
  return postJSON<ScreenerResponse>("/api/screener", body);
}

export function runFactorEval(body: FactorEvalRequest): Promise<FactorEvalResponse> {
  return postJSON<FactorEvalResponse>("/api/factor-eval", body);
}

// --- ML 模型训练(Phase A API / Phase C UI) ---

export function createMLModel(body: MLModelCreate): Promise<MLModelSummaryOut> {
  return postJSON<MLModelSummaryOut>("/api/ml-models", body);
}

export function fetchMLModel(id: number): Promise<MLModelDetailOut> {
  return getJSON<MLModelDetailOut>(`/api/ml-models/${id}`);
}

export function fetchMLModels(): Promise<MLModelSummaryOut[]> {
  return getJSON<MLModelSummaryOut[]>("/api/ml-models");
}

export function createMLSweep(body: MLSweepCreate): Promise<MLSweepSummaryOut> {
  return postJSON<MLSweepSummaryOut>("/api/ml-sweeps", body);
}

/** 某个算法认识的全部超参名,用来给网格那一栏做补全。 */
export function fetchHyperparamNames(algorithm: MLAlgorithm): Promise<HyperparamNamesOut> {
  return getJSON<HyperparamNamesOut>(`/api/ml-hyperparams/${algorithm}`);
}

// --- 鉴权(Task 32) ---

export function fetchAuthMode(): Promise<AuthModeOut> {
  return getJSON<AuthModeOut>("/api/auth/mode");
}

export function register(email: string, password: string): Promise<TokenResponse> {
  return postJSON<TokenResponse>("/api/auth/register", { email, password });
}

export function login(email: string, password: string): Promise<TokenResponse> {
  return postJSON<TokenResponse>("/api/auth/login", { email, password });
}

export function fetchMe(): Promise<UserOut> {
  return getJSON<UserOut>("/api/auth/me");
}
