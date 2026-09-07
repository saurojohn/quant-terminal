import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AutoTradeConfigForm } from "./AutoTradeConfigForm";
import * as apiClient from "../api/client";
import type { AutoTradeConfigOut, AutoTradeRunOut } from "./types";
import type { MLModelSummaryOut } from "../models/types";

const MODELS: MLModelSummaryOut[] = [
  {
    id: 4, name: "phase-b-verify", status: "completed", algorithm: "ridge", progress_pct: 100,
    universe_id: 10, target_horizon: 1, created_at: "2026-08-11T00:00:00Z", finished_at: "2026-08-11T00:01:00Z",
    error: null,
  },
  {
    id: 6, name: "still-training", status: "running", algorithm: "ridge", progress_pct: 40,
    universe_id: 10, target_horizon: 1, created_at: "2026-08-11T00:00:00Z", finished_at: null, error: null,
  },
];

const UNIVERSES = [{ id: 10, name: "E2E演练池" }];

function config(overrides: Partial<AutoTradeConfigOut> = {}): AutoTradeConfigOut {
  return {
    account_id: 51, model_id: 4, universe_id: 10, enabled: true, top_n: 1, allow_short: false,
    leverage_cap: "1.0000", interval: "1h", min_rebalance_interval_minutes: 1,
    margin_buffer: "0.1000000000", min_weight_change: "0.0050000000", min_score: null, maker_offset_bps: null, max_notional_per_tick: null, max_bar_participation: null,
    max_drawdown_pct: null, max_daily_loss_pct: null,
    kill_switch_tripped: false, kill_switch_reason: null, last_run_at: "2026-08-11T13:30:00Z",
    created_at: "2026-08-11T13:26:03Z", updated_at: "2026-08-11T13:30:01Z",
    ...overrides,
  };
}

function run(overrides: Partial<AutoTradeRunOut> = {}): AutoTradeRunOut {
  return {
    id: 1, account_id: 51, ts: "2026-08-11T13:30:00Z",
    target_weights: { "ETH/USDT:USDT": "1" }, achieved_weights: { "ETH/USDT:USDT": "0.9" },
    skipped: [], scaled_down: "0.9", order_count: 1, error: null, created_at: "2026-08-11T13:30:01Z",
    model_id: 4, score_summary: null,
    ...overrides,
  };
}

function renderForm(accountId = 51, isLive = false) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <AutoTradeConfigForm accountId={accountId} isLive={isLive} />
    </QueryClientProvider>,
  );
}

describe("<AutoTradeConfigForm />", () => {
  afterEach(() => vi.restoreAllMocks());

  function stubDeps() {
    vi.spyOn(apiClient, "fetchMLModels").mockResolvedValue(MODELS);
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue(UNIVERSES as never);
  }

  it("shows an empty form and only lists completed models when no config exists yet", async () => {
    stubDeps();
    vi.spyOn(apiClient, "fetchAutoTradeConfig").mockRejectedValue(new Error("404"));

    renderForm();

    await waitFor(() => expect(screen.getByText("自动调仓")).toBeInTheDocument());
    expect(screen.getByRole("option", { name: /phase-b-verify/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /still-training/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "创建配置" })).toBeInTheDocument();
    expect(screen.queryByTestId("kill-switch-banner")).not.toBeInTheDocument();
  });

  it("pre-fills the form from an existing config", async () => {
    stubDeps();
    vi.spyOn(apiClient, "fetchAutoTradeConfig").mockResolvedValue(config());
    vi.spyOn(apiClient, "fetchAutoTradeRuns").mockResolvedValue([]);

    renderForm();

    await waitFor(() => expect(screen.getByLabelText("Top N(做多标的数)")).toHaveValue(1));
    expect(screen.getByLabelText("组合杠杆上限")).toHaveValue("1.0000");
    expect(screen.getByRole("button", { name: "更新配置" })).toBeInTheDocument();
  });

  it("shows the kill switch banner and lets the user reset it", async () => {
    stubDeps();
    vi.spyOn(apiClient, "fetchAutoTradeConfig").mockResolvedValue(
      config({ kill_switch_tripped: true, kill_switch_reason: "RuntimeError: 模拟故障" }),
    );
    vi.spyOn(apiClient, "fetchAutoTradeRuns").mockResolvedValue([]);
    const resetSpy = vi.spyOn(apiClient, "resetAutoTradeKillSwitch").mockResolvedValue(config());

    renderForm();

    await waitFor(() => expect(screen.getByTestId("kill-switch-banner")).toBeInTheDocument());
    expect(screen.getByText(/RuntimeError: 模拟故障/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /复位熔断/ }));
    await waitFor(() => expect(resetSpy).toHaveBeenCalledWith(51));
  });

  it("submits the built request when the form is valid", async () => {
    stubDeps();
    vi.spyOn(apiClient, "fetchAutoTradeConfig").mockRejectedValue(new Error("404"));
    const upsertSpy = vi.spyOn(apiClient, "upsertAutoTradeConfig").mockResolvedValue(config());

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("驱动模型")).toBeInTheDocument());

    await userEvent.selectOptions(screen.getByLabelText("驱动模型"), "4");
    await userEvent.selectOptions(screen.getByLabelText("标的池"), "10");
    await userEvent.click(screen.getByRole("button", { name: "创建配置" }));

    await waitFor(() =>
      expect(upsertSpy).toHaveBeenCalledWith(
        51,
        expect.objectContaining({ model_id: 4, universe_id: 10, enabled: false, top_n: 3 }),
      ),
    );
  });

  it("renders the recent runs table once a config and runs exist", async () => {
    stubDeps();
    vi.spyOn(apiClient, "fetchAutoTradeConfig").mockResolvedValue(config());
    vi.spyOn(apiClient, "fetchAutoTradeRuns").mockResolvedValue([run()]);

    renderForm();

    await waitFor(() => expect(screen.getByText("最近调仓记录")).toBeInTheDocument());
    expect(screen.getByText(/ETH\/USDT:USDT: 100.00%/)).toBeInTheDocument();
  });

  describe("打分留痕", () => {
    const scored = (top: number) => ({
      universe_size: 2, selected_size: 1, selected_mean: top, universe_mean: top - 0.00005,
      edge: 0.00005, dispersion: 0.00005,
      top_symbol: "ETH/USDT:USDT", top_score: top,
      bottom_symbol: "BTC/USDT:USDT", bottom_score: top - 0.0001,
    });

    it("全池最高分为负时给出提示——满仓组合掩盖了这件事", async () => {
      // 真实数据里出现过:两个标的分别 -0.00113 / -0.00123,模型预测都要跌,
      // 而目标权重那一列只会告诉你"做多 ETH 100%"。
      stubDeps();
      vi.spyOn(apiClient, "fetchAutoTradeConfig").mockResolvedValue(config({ allow_short: false }));
      vi.spyOn(apiClient, "fetchAutoTradeRuns").mockResolvedValue([
        run({ score_summary: scored(-0.0011308402107015631) }),
      ]);

      renderForm();

      await waitFor(() => expect(screen.getByText("全池最高分为负")).toBeInTheDocument());
    });

    it("最高分为正时不提示", async () => {
      stubDeps();
      vi.spyOn(apiClient, "fetchAutoTradeConfig").mockResolvedValue(config({ allow_short: false }));
      vi.spyOn(apiClient, "fetchAutoTradeRuns").mockResolvedValue([
        run({ score_summary: scored(0.0031) }),
      ]);

      renderForm();

      await waitFor(() => expect(screen.getByText("最近调仓记录")).toBeInTheDocument());
      expect(screen.queryByText("全池最高分为负")).not.toBeInTheDocument();
    });

    it("开了做空就不提示——拿负分标的做空正是策略的本意", async () => {
      stubDeps();
      vi.spyOn(apiClient, "fetchAutoTradeConfig").mockResolvedValue(config({ allow_short: true }));
      vi.spyOn(apiClient, "fetchAutoTradeRuns").mockResolvedValue([
        run({ score_summary: scored(-0.0011) }),
      ]);

      renderForm();

      await waitFor(() => expect(screen.getByText("最近调仓记录")).toBeInTheDocument());
      expect(screen.queryByText("全池最高分为负")).not.toBeInTheDocument();
    });

    it("后端还没升级、字段整个缺失时也不白屏", async () => {
      // 滚动发布期间前端会打到旧实例。实测过一次:严格判 `=== null` 让
      // undefined 漏进格式化函数,整页白屏。
      stubDeps();
      vi.spyOn(apiClient, "fetchAutoTradeConfig").mockResolvedValue(config());
      const legacy = run();
      delete (legacy as { score_summary?: unknown }).score_summary;
      vi.spyOn(apiClient, "fetchAutoTradeRuns").mockResolvedValue([legacy]);

      renderForm();

      await waitFor(() => expect(screen.getByText("最近调仓记录")).toBeInTheDocument());
      expect(screen.queryByText(/\d+ 选 \d+/)).not.toBeInTheDocument();
    });

    it("没走到打分那一步的轮次显示「—」,不显示一个编出来的摘要", async () => {
      stubDeps();
      vi.spyOn(apiClient, "fetchAutoTradeConfig").mockResolvedValue(config());
      vi.spyOn(apiClient, "fetchAutoTradeRuns").mockResolvedValue([
        run({ score_summary: null, error: "标的池为空" }),
      ]);

      renderForm();

      await waitFor(() => expect(screen.getByText("标的池为空")).toBeInTheDocument());
      expect(screen.queryByText(/\d+ 选 \d+/)).not.toBeInTheDocument();
    });
  });

  describe("实盘账户(实盘 Phase 4)", () => {
    it("shows the live warning and the notional cap field, not the paper warning", async () => {
      stubDeps();
      vi.spyOn(apiClient, "fetchAutoTradeConfig").mockRejectedValue(new Error("404"));

      renderForm(51, true);

      await waitFor(() => expect(screen.getByText("自动调仓")).toBeInTheDocument());
      expect(screen.getByText(/这是实盘账户/)).toBeInTheDocument();
      expect(screen.queryByText(/即便是模拟盘/)).not.toBeInTheDocument();
      expect(screen.getByLabelText("单次调仓下单成交额上限(实盘必填)")).toBeInTheDocument();
    });

    it("does not show the notional cap field for a paper account", async () => {
      stubDeps();
      vi.spyOn(apiClient, "fetchAutoTradeConfig").mockRejectedValue(new Error("404"));

      renderForm(51, false);

      await waitFor(() => expect(screen.getByText("自动调仓")).toBeInTheDocument());
      expect(screen.queryByLabelText("单次调仓下单成交额上限(实盘必填)")).not.toBeInTheDocument();
    });

    it("blocks enabling until all three live safety valves are filled in", async () => {
      stubDeps();
      vi.spyOn(apiClient, "fetchAutoTradeConfig").mockRejectedValue(new Error("404"));
      const upsertSpy = vi.spyOn(apiClient, "upsertAutoTradeConfig").mockResolvedValue(
        config({ max_notional_per_tick: "10000.00000000" }),
      );

      renderForm(51, true);
      await waitFor(() => expect(screen.getByLabelText("驱动模型")).toBeInTheDocument());
      await userEvent.selectOptions(screen.getByLabelText("驱动模型"), "4");
      await userEvent.selectOptions(screen.getByLabelText("标的池"), "10");
      await userEvent.click(screen.getByLabelText("启用自动调仓"));

      // 勾了"启用"但三条安全阀都还没填——不该能提交。
      expect(screen.getByRole("button", { name: "创建配置" })).toBeDisabled();

      await userEvent.type(screen.getByLabelText("单次调仓下单成交额上限(实盘必填)"), "10000");
      // **只填名义价值上限还不够。** 它约束的是"单次调仓能做多大动作",
      // 不会因为账户在亏钱而停手——回撤/日亏那两条才会。
      expect(screen.getByRole("button", { name: "创建配置" })).toBeDisabled();

      await userEvent.type(screen.getByLabelText("回撤上限(实盘必填)"), "0.15");
      expect(screen.getByRole("button", { name: "创建配置" })).toBeDisabled();

      await userEvent.type(screen.getByLabelText("日亏上限(实盘必填)"), "0.10");
      await waitFor(() => expect(screen.getByRole("button", { name: "创建配置" })).toBeEnabled());
      await userEvent.click(screen.getByRole("button", { name: "创建配置" }));

      await waitFor(() =>
        expect(upsertSpy).toHaveBeenCalledWith(
          51,
          expect.objectContaining({
            enabled: true,
            max_notional_per_tick: "10000",
            max_drawdown_pct: "0.15",
            max_daily_loss_pct: "0.10",
          }),
        ),
      );
    });
  });
});
