import { describe, expect, it } from "vitest";
import {
  ML_SORT_METRICS,
  bestPointModelId,
  isIndistinguishable,
  metricValue,
  sortPoints,
} from "./mlSweepGrid";
import type { MLSweepPointOut } from "./types";

function point(
  modelId: number,
  metrics: Partial<{ rmse: number; mae: number; r2: number; icMean: number; foldsPositive: number }> | null,
): MLSweepPointOut {
  return {
    model_id: modelId,
    status: metrics === null ? "running" : "completed",
    hyperparams: { alpha: modelId },
    val_metrics:
      metrics === null
        ? null
        : {
            ic_summary: {
              mean: metrics.icMean ?? null,
              ir: null,
              std: null,
              t_stat: null,
              p_value: null,
              ci_low: null,
              ci_high: null,
              sample_periods: 0,
              avg_cross_section_size: null,
            },
            rmse: metrics.rmse ?? null,
            mae: metrics.mae ?? null,
            r2: metrics.r2 ?? null,
            train_row_count: 100,
            val_row_count: 50,
            folds_positive: metrics.foldsPositive,
          },
    error: null,
  } as MLSweepPointOut;
}

describe("metricValue", () => {
  it("IC 藏在 ic_summary 下面一层", () => {
    expect(metricValue(point(1, { icMean: 0.03 }), "ic_mean")).toBe(0.03);
  });

  it("还没跑完的点没有数值", () => {
    expect(metricValue(point(1, null), "rmse")).toBeNull();
  });

  it("横截面标的少于 3 个时 IC 整段为 null——那不是「模型不好」", () => {
    // 后端 `compute_ic_series` 会跳过这种时间点。
    expect(metricValue(point(1, { rmse: 0.002 }), "ic_mean")).toBeNull();
  });

  it("读得到误差类指标", () => {
    const p = point(1, { rmse: 0.0025, mae: 0.0018, r2: 0.0017 });
    expect(metricValue(p, "rmse")).toBe(0.0025);
    expect(metricValue(p, "mae")).toBe(0.0018);
    expect(metricValue(p, "r2")).toBe(0.0017);
  });
});

describe("sortPoints", () => {
  it("RMSE 越小越好", () => {
    const points = [point(1, { rmse: 0.005 }), point(2, { rmse: 0.002 }), point(3, { rmse: 0.009 })];
    expect(sortPoints(points, "rmse").map((p) => p.model_id)).toEqual([2, 1, 3]);
  });

  it("IC 越大越好", () => {
    const points = [point(1, { icMean: 0.01 }), point(2, { icMean: 0.05 })];
    expect(sortPoints(points, "ic_mean").map((p) => p.model_id)).toEqual([2, 1]);
  });

  it("没数值的点一律沉底", () => {
    // 把一个还在跑的格子排在第一或最后都是在暗示一个它还没有的结论。
    const points = [point(1, null), point(2, { rmse: 0.002 })];
    expect(sortPoints(points, "rmse").map((p) => p.model_id)).toEqual([2, 1]);
  });

  it("全都没数值时按 id 稳定排序", () => {
    const points = [point(3, null), point(1, null)];
    expect(sortPoints(points, "rmse").map((p) => p.model_id)).toEqual([1, 3]);
  });

  it("每个指标的方向都声明了", () => {
    // 漏一个就会把"越小越好"的指标按"越大越好"排,而结果表看起来完全正常。
    for (const metric of ML_SORT_METRICS) {
      expect(typeof metric.higherIsBetter).toBe("boolean");
    }
  });
});

describe("bestPointModelId", () => {
  it("指出最好的那一格", () => {
    const points = [point(1, { rmse: 0.005 }), point(2, { rmse: 0.002 })];
    expect(bestPointModelId(points, "rmse")).toBe(2);
  });

  it("并列第一时不挑——高亮其中任意一个都是在暗示它更好", () => {
    const points = [point(1, { rmse: 0.002 }), point(2, { rmse: 0.002 })];
    expect(bestPointModelId(points, "rmse")).toBeNull();
  });

  it("只有一个有数值时不挑", () => {
    const points = [point(1, { rmse: 0.002 }), point(2, null)];
    expect(bestPointModelId(points, "rmse")).toBeNull();
  });
});

describe("isIndistinguishable", () => {
  it("差在小数点后第五位的三个数算作没有差别", () => {
    // 这是账户上真实跑出来的三个 alpha:0.0025238 / 0.0025168 / 0.0025169。
    // 表格会把它们排出一二三名,看起来像是分出了胜负。
    const points = [
      point(1, { rmse: 0.0025238907607472794 }),
      point(2, { rmse: 0.002516848430365583 }),
      point(3, { rmse: 0.0025169302498782666 }),
    ];
    expect(isIndistinguishable(points, "rmse")).toBe(true);
  });

  it("差出一倍就不算没有差别", () => {
    const points = [point(1, { rmse: 0.001 }), point(2, { rmse: 0.002 })];
    expect(isIndistinguishable(points, "rmse")).toBe(false);
  });

  it("用相对差而不是绝对差——不同指标量级差好几个数量级", () => {
    // IC 是 0.0x 量级,同样的相对差应当得到同样的结论。
    const tiny = [point(1, { icMean: 0.0100 }), point(2, { icMean: 0.0101 })];
    const big = [point(1, { r2: 100 }), point(2, { r2: 101 })];
    expect(isIndistinguishable(tiny, "ic_mean")).toBe(isIndistinguishable(big, "r2"));
  });

  it("只有一个点时不下结论", () => {
    expect(isIndistinguishable([point(1, { rmse: 0.002 })], "rmse")).toBe(false);
  });

  it("全都没数值时不下结论", () => {
    expect(isIndistinguishable([point(1, null), point(2, null)], "rmse")).toBe(false);
  });
});
