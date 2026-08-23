import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ModelForm } from "./ModelForm";
import * as apiClient from "../api/client";
import type { MLModelDetailOut, MLModelSummaryOut } from "./types";
import type { FactorOut } from "../screener/types";

const FACTORS: FactorOut[] = [
  { name: "momentum_7", description: "过去 7 根 bar 的累计收益率", lookback: 7 },
  { name: "rsi_14", description: "14 周期相对强弱指标", lookback: 14 },
  // 已训练完成的 ML 模型也会出现在 /api/factors 里(Phase B)——训练特征
  // 选择器必须把它过滤掉,不能让用户选一个必然导致训练失败的组合。
  { name: "ml_model_1", description: "训练模型 #1 预测的未来收益率", lookback: 14 },
];

const UNIVERSES = [{ id: 1, name: "测试标的池" }];

function summary(overrides: Partial<MLModelSummaryOut> = {}): MLModelSummaryOut {
  return {
    id: 1,
    name: "test-model",
    status: "pending",
    algorithm: "ridge",
    progress_pct: 0,
    universe_id: 1,
    target_horizon: 1,
    created_at: "2026-01-01T00:00:00Z",
    finished_at: null,
    error: null,
    ...overrides,
  };
}

function renderForm(onCompleted?: (id: number) => void, onSweepCreated?: (id: number) => void) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ModelForm onCompleted={onCompleted} onSweepCreated={onSweepCreated} />
    </QueryClientProvider>,
  );
}

async function enterSweepMode(): Promise<void> {
  await userEvent.selectOptions(screen.getByLabelText("模式"), "sweep");
}

async function fillAxis(row: number, name: string, values: string): Promise<void> {
  await userEvent.type(screen.getByLabelText(`超参名 ${row}`), name);
  await userEvent.type(screen.getByLabelText(`取值 ${row}`), values);
}

async function fillMinimumValidForm(): Promise<void> {
  await userEvent.type(screen.getByLabelText("模型名称"), "my-model");
  await userEvent.click(screen.getByLabelText("momentum_7"));
  await userEvent.selectOptions(screen.getByLabelText("标的池"), "1");
  await userEvent.type(screen.getByLabelText("训练开始"), "2026-01-01T00:00");
  await userEvent.type(screen.getByLabelText("训练结束"), "2026-01-05T00:00");
  await userEvent.type(screen.getByLabelText("验证开始"), "2026-01-05T00:00");
  await userEvent.type(screen.getByLabelText("验证结束"), "2026-01-08T00:00");
}

describe("<ModelForm />", () => {
  beforeEach(() => {
    vi.spyOn(apiClient, "fetchFactors").mockResolvedValue(FACTORS);
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue(UNIVERSES as never);
  });

  afterEach(() => vi.restoreAllMocks());

  it("only lists static kernel factors as selectable features, not ML models", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
    expect(screen.getByLabelText("rsi_14")).toBeInTheDocument();
    expect(screen.queryByLabelText("ml_model_1")).not.toBeInTheDocument();
  });

  it("disables submit until the form is valid, and re-enables once it is", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());

    expect(screen.getByRole("button", { name: /开始训练/ })).toBeDisabled();
    await fillMinimumValidForm();
    await waitFor(() => expect(screen.getByRole("button", { name: /开始训练/ })).toBeEnabled());
  });

  it("submits the built request and shows the returned id", async () => {
    const createSpy = vi.spyOn(apiClient, "createMLModel").mockResolvedValue(summary());
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue({
      ...summary(),
      feature_factor_names: ["momentum_7"],
      interval: "1h",
      train_start: "2026-01-01T00:00:00Z",
      train_end: "2026-01-05T00:00:00Z",
      val_start: "2026-01-05T00:00:00Z",
      val_end: "2026-01-08T00:00:00Z",
      sample_interval_hours: 4,
      hyperparams: {},
      result: null,
    } as MLModelDetailOut);

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始训练/ }));

    await waitFor(() => expect(screen.getByTestId("model-progress")).toHaveTextContent("#1"));
    expect(createSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "my-model",
        algorithm: "ridge",
        feature_factor_names: ["momentum_7"],
        universe_id: 1,
        train_start: new Date("2026-01-01T00:00").toISOString(),
        val_end: new Date("2026-01-08T00:00").toISOString(),
        hyperparams: {},
      }),
    );
  });

  it("rejects a validation window overlapping the training window before submitting", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
    await fillMinimumValidForm();

    // 验证集开始时间改到训练集结束之前——必须重新变成不可提交状态。
    const valStart = screen.getByLabelText("验证开始");
    await userEvent.clear(valStart);
    await userEvent.type(valStart, "2026-01-03T00:00");

    await waitFor(() => expect(screen.getByRole("button", { name: /开始训练/ })).toBeDisabled());
    expect(screen.getByText("不能早于训练集结束时间——验证集不能与训练集重叠")).toBeInTheDocument();
  });

  it("shows the failure error detail when training fails", async () => {
    vi.spyOn(apiClient, "createMLModel").mockResolvedValue(summary());
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue({
      ...summary({ status: "failed", error: "TrainingDataError: 标的池为空" }),
      feature_factor_names: ["momentum_7"],
      interval: "1h",
      train_start: "2026-01-01T00:00:00Z",
      train_end: "2026-01-05T00:00:00Z",
      val_start: "2026-01-05T00:00:00Z",
      val_end: "2026-01-08T00:00:00Z",
      sample_interval_hours: 4,
      hyperparams: {},
      result: null,
    } as MLModelDetailOut);

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始训练/ }));

    await waitFor(() => expect(screen.getByText(/TrainingDataError/)).toBeInTheDocument());
  });
  describe("超参搜索模式", () => {
    const SWEEP = {
      id: 7,
      name: "my-model",
      algorithm: "ridge",
      grid: { alpha: [0.1, 1, 10] },
      created_at: "2026-01-01T00:00:00Z",
      total_points: 3,
      completed_points: 0,
      failed_points: 0,
    };

    beforeEach(() => {
      vi.spyOn(apiClient, "fetchHyperparamNames").mockResolvedValue({
        algorithm: "ridge",
        names: ["alpha", "fit_intercept", "max_iter", "solver"],
      });
    });

    it("默认是单次训练——搜索那一栏不该在没选它的时候占着地方", async () => {
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
      expect(screen.queryByLabelText("超参名 1")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: /开始训练/ })).toBeInTheDocument();
    });

    it("**把网格提交出去,并且带上整份训练配置**", async () => {
      // 搜索的意义在于各格之间只有超参不同;配置漏掉一半的话这张表比较的
      // 就不是超参了。
      const createSpy = vi.spyOn(apiClient, "createMLSweep").mockResolvedValue(SWEEP as never);
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());

      await fillMinimumValidForm();
      await enterSweepMode();
      await fillAxis(1, "alpha", "0.1, 1, 10");
      await userEvent.click(screen.getByRole("button", { name: /开始搜索/ }));

      await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1));
      const body = createSpy.mock.calls[0][0];
      expect(body.grid).toEqual({ alpha: [0.1, 1, 10] });
      expect(body.name).toBe("my-model");
      expect(body.feature_factor_names).toEqual(["momentum_7"]);
      expect(body.universe_id).toBe(1);
      expect(body.train_start).toBeTruthy();
    });

    it("提交成功后直接跳到结果表", async () => {
      vi.spyOn(apiClient, "createMLSweep").mockResolvedValue(SWEEP as never);
      const onSweepCreated = vi.fn();
      renderForm(undefined, onSweepCreated);
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());

      await fillMinimumValidForm();
      await enterSweepMode();
      await fillAxis(1, "alpha", "0.1, 1, 10");
      await userEvent.click(screen.getByRole("button", { name: /开始搜索/ }));

      await waitFor(() => expect(onSweepCreated).toHaveBeenCalledWith(7));
    });

    it("**搜索模式下不能走单次训练那条路**", async () => {
      // 两个 mutation 共用一个提交按钮,分支写反的话用户按下"开始搜索"
      // 得到的是一个普通模型,而且要等它跑完才看得出来。
      const modelSpy = vi.spyOn(apiClient, "createMLModel").mockResolvedValue(summary());
      vi.spyOn(apiClient, "createMLSweep").mockResolvedValue(SWEEP as never);
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());

      await fillMinimumValidForm();
      await enterSweepMode();
      await fillAxis(1, "alpha", "0.1, 1");
      await userEvent.click(screen.getByRole("button", { name: /开始搜索/ }));

      await waitFor(() => expect(apiClient.createMLSweep).toHaveBeenCalled());
      expect(modelSpy).not.toHaveBeenCalled();
    });

    it("**组合数在按下之前就显示出来**", async () => {
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
      await enterSweepMode();

      expect(screen.getByTestId("grid-combinations")).toHaveTextContent("还没有填任何取值");
      await fillAxis(1, "alpha", "0.1, 1, 10");
      await userEvent.click(screen.getByRole("button", { name: "+ 添加一个超参" }));
      await fillAxis(2, "max_iter", "100, 200");
      expect(screen.getByTestId("grid-combinations")).toHaveTextContent("将展开成 6 次训练");
    });

    it("网格非法时按钮是禁用的,哪怕训练配置本身填齐了", async () => {
      const createSpy = vi.spyOn(apiClient, "createMLSweep").mockResolvedValue(SWEEP as never);
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());

      await fillMinimumValidForm();
      await enterSweepMode();
      // 一根轴都没填。
      expect(screen.getByRole("button", { name: /开始搜索/ })).toBeDisabled();
      expect(createSpy).not.toHaveBeenCalled();
    });

    it("**有非法行时不报组合数**——那个数字会在修好之后变", async () => {
      // 报"将展开成 3 次训练"等于替用户做了一个他还没做完的决定:那一行
      // 修好之后 3 会变成别的数。
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
      await enterSweepMode();
      await fillAxis(1, "alpha", "0.1, 1, 10");
      expect(screen.getByTestId("grid-combinations")).toHaveTextContent("将展开成 3 次训练");

      await userEvent.click(screen.getByRole("button", { name: "+ 添加一个超参" }));
      await fillAxis(2, "max_iter", "100, 100");
      expect(screen.getByTestId("grid-combinations")).toHaveTextContent("先修好上面标红的行");
      expect(screen.getByRole("button", { name: "开始搜索" })).toBeInTheDocument();
    });

    it("行内错误就显示在那一行上,不是笼统一句「有错」", async () => {
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
      await enterSweepMode();
      await fillAxis(1, "alpha", "1, 1");
      expect(screen.getByText("取值有重复")).toBeInTheDocument();
    });

    it("超参名的补全清单来自后端,跟着算法走", async () => {
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
      await enterSweepMode();

      await waitFor(() =>
        expect(document.querySelectorAll("#mf-hyperparam-names option")).toHaveLength(4),
      );
      await userEvent.selectOptions(screen.getByLabelText("算法"), "hist_gradient_boosting");
      await waitFor(() =>
        expect(apiClient.fetchHyperparamNames).toHaveBeenCalledWith("hist_gradient_boosting"),
      );
    });

    it("最后一行不给删——删光了就没有地方能把它加回来", async () => {
      renderForm();
      await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
      await enterSweepMode();

      expect(screen.getByLabelText("删除第 1 行")).toBeDisabled();
      await userEvent.click(screen.getByRole("button", { name: "+ 添加一个超参" }));
      expect(screen.getByLabelText("删除第 1 行")).toBeEnabled();
      await userEvent.click(screen.getByLabelText("删除第 1 行"));
      expect(screen.queryByLabelText("超参名 2")).not.toBeInTheDocument();
    });
  });
});
