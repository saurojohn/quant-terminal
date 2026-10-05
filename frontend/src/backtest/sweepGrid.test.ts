import { describe, expect, it } from "vitest";
import {
  MAX_SWEEP_POINTS,
  bestPointRunId,
  hasWindowAxis,
  isSweepable,
  metricValue,
  neighbourhoods,
  outOfSampleRows,
  parseAxis,
  sortPoints,
  summarizeCostGrid,
  summarizeGrid,
  validateGrid,
} from "./sweepGrid";
import type { ParamFieldSchema, PerformanceReportOut, SweepPointOut } from "./types";

const INT: ParamFieldSchema = { type: "int", default: 3, description: "" };
const DECIMAL: ParamFieldSchema = { type: "decimal", default: 1.5, description: "" };
const PERIOD: ParamFieldSchema = { type: "period", default: "1d", description: "" };
const BOOL: ParamFieldSchema = { type: "bool", default: false, description: "" };

describe("isSweepable", () => {
  it("扫数值和周期,不扫布尔与枚举", () => {
    expect(isSweepable(INT)).toBe(true);
    expect(isSweepable(DECIMAL)).toBe(true);
    expect(isSweepable(PERIOD)).toBe(true);
    expect(isSweepable(BOOL)).toBe(false);
    expect(isSweepable({ type: "weighting", default: "equal", description: "" })).toBe(false);
  });
});

describe("parseAxis", () => {
  it("按逗号切分并去掉空白", () => {
    expect(parseAxis(" 1, 2 ,3 ", INT).values).toEqual([1, 2, 3]);
  });

  it("空白输入不是错误——那表示这个参数不扫", () => {
    expect(parseAxis("   ", INT)).toEqual({ values: [], error: null });
  });

  it("整数参数拒绝小数", () => {
    expect(parseAxis("1, 2.5", INT).error).toContain("整数");
  });

  it("小数参数接受小数", () => {
    expect(parseAxis("0.5, 1.5", DECIMAL).values).toEqual([0.5, 1.5]);
  });

  it("拒绝非正数——所有可扫参数都是正的", () => {
    expect(parseAxis("1, -2", INT).error).toContain("正数");
    expect(parseAxis("0", INT).error).toContain("正数");
  });

  it("周期参数按周期格式校验", () => {
    expect(parseAxis("4h, 1d, 1w", PERIOD).values).toEqual(["4h", "1d", "1w"]);
    expect(parseAxis("4x", PERIOD).error).toContain("合法周期");
  });

  it("拒绝重复取值,与后端同一条规则", () => {
    expect(parseAxis("1, 2, 2", INT).error).toContain("重复");
  });
});

describe("summarizeGrid", () => {
  const schema = { top_n: INT, rebalance: PERIOD, allow_short: BOOL };

  it("只收集填了取值的参数", () => {
    const summary = summarizeGrid({ top_n: "1,2,3", rebalance: "" }, schema);
    expect(summary.grid).toEqual({ top_n: [1, 2, 3] });
    expect(summary.combinations).toBe(3);
  });

  it("多个参数相乘", () => {
    const summary = summarizeGrid({ top_n: "1,2", rebalance: "4h,1d,1w" }, schema);
    expect(summary.combinations).toBe(6);
  });

  it("什么都没填时组合数是 0,不是 1", () => {
    // 1 会让"提交一个空网格"看起来合法——那会展开成一次没有任何变量的
    // 回测,和单次回测完全一样,只是多了一层扫描包装。
    expect(summarizeGrid({}, schema).combinations).toBe(0);
  });

  it("非法行进 errors,不进 grid", () => {
    const summary = summarizeGrid({ top_n: "1,abc" }, schema);
    expect(summary.errors.top_n).toBeTruthy();
    expect(summary.grid.top_n).toBeUndefined();
  });

  it("不可扫的参数即使填了也被忽略", () => {
    expect(summarizeGrid({ allow_short: "1,2" }, schema).grid).toEqual({});
  });
});

describe("validateGrid", () => {
  const schema = { top_n: INT };

  it("空网格给出可操作的提示", () => {
    expect(validateGrid(summarizeGrid({}, schema))).toContain("至少");
  });

  it("有非法行时先报非法", () => {
    expect(validateGrid(summarizeGrid({ top_n: "abc" }, schema))).toContain("非法");
  });

  it("超过上限时把实际组合数说出来", () => {
    const values = Array.from({ length: 9 }, (_, i) => i + 1).join(",");
    const summary = summarizeGrid({ a: values, b: values }, { a: INT, b: INT });
    const error = validateGrid(summary);
    expect(error).toContain("81");
    expect(error).toContain(String(MAX_SWEEP_POINTS));
  });

  it("恰好等于上限时放行", () => {
    const eight = "1,2,3,4,5,6,7,8";
    const summary = summarizeGrid({ a: eight, b: eight }, { a: INT, b: INT });
    expect(summary.combinations).toBe(MAX_SWEEP_POINTS);
    expect(validateGrid(summary)).toBeNull();
  });
});

// ----------------------------------------------------------------------

function makePoint(
  runId: number,
  metrics: Partial<PerformanceReportOut> | null,
  status: SweepPointOut["status"] = "completed",
): SweepPointOut {
  return {
    run_id: runId,
    start: "2026-01-01T00:00:00Z",
    end: "2026-02-01T00:00:00Z",
    status,
    progress_pct: metrics === null ? 40 : 100,
    params: { top_n: runId },
    metrics:
      metrics === null
        ? null
        : ({
            total_return: "0",
            sharpe: null,
            sortino: null,
            calmar: null,
            drawdown: { max_drawdown: "0" },
            ...metrics,
          } as PerformanceReportOut),
    error: null,
  };
}

describe("metricValue", () => {
  it("最大回撤要从嵌套的 drawdown 里取", () => {
    const point = makePoint(1, { drawdown: { max_drawdown: "0.15" } as never });
    expect(metricValue(point, "max_drawdown")).toBe(0.15);
  });

  it("还没跑完的点没有数值", () => {
    expect(metricValue(makePoint(1, null, "running"), "total_return")).toBeNull();
  });

  it("指标本身为 null(如样本太少算不出夏普)也是没数值", () => {
    expect(metricValue(makePoint(1, { sharpe: null }), "sharpe")).toBeNull();
  });
});

describe("sortPoints", () => {
  it("收益越高越靠前", () => {
    const points = [
      makePoint(1, { total_return: "0.1" }),
      makePoint(2, { total_return: "0.5" }),
      makePoint(3, { total_return: "0.3" }),
    ];
    expect(sortPoints(points, "total_return").map((p) => p.run_id)).toEqual([2, 3, 1]);
  });

  it("最大回撤越小越靠前——它是唯一一个反向的指标", () => {
    const points = [
      makePoint(1, { drawdown: { max_drawdown: "0.3" } as never }),
      makePoint(2, { drawdown: { max_drawdown: "0.1" } as never }),
    ];
    expect(sortPoints(points, "max_drawdown").map((p) => p.run_id)).toEqual([2, 1]);
  });

  it("没有数值的点一律沉底,不参与好坏比较", () => {
    // 把还在跑的格子排到第一或最后都是在暗示一个它还没有的结论;沉底是
    // 唯一不说话的位置。
    const points = [
      makePoint(1, null, "running"),
      makePoint(2, { total_return: "-0.9" }),
      makePoint(3, null, "failed"),
    ];
    expect(sortPoints(points, "total_return").map((p) => p.run_id)).toEqual([2, 1, 3]);
  });

  it("不修改传入的数组", () => {
    const points = [makePoint(1, { total_return: "0.1" }), makePoint(2, { total_return: "0.9" })];
    sortPoints(points, "total_return");
    expect(points.map((p) => p.run_id)).toEqual([1, 2]);
  });
});

describe("bestPointRunId", () => {
  it("挑出最优的那一格", () => {
    const points = [
      makePoint(1, { total_return: "0.1" }),
      makePoint(2, { total_return: "0.5" }),
    ];
    expect(bestPointRunId(points, "total_return")).toBe(2);
  });

  it("并列第一时不高亮——高亮任意一个都是在暗示它更好", () => {
    const points = [
      makePoint(1, { total_return: "0.5" }),
      makePoint(2, { total_return: "0.5" }),
    ];
    expect(bestPointRunId(points, "total_return")).toBeNull();
  });

  it("只有一个点跑完时不高亮", () => {
    const points = [makePoint(1, { total_return: "0.5" }), makePoint(2, null, "running")];
    expect(bestPointRunId(points, "total_return")).toBeNull();
  });

  it("一个都没跑完时不高亮", () => {
    expect(bestPointRunId([makePoint(1, null, "running")], "total_return")).toBeNull();
  });
});

describe("成本网格(summarizeCostGrid)", () => {
  it("留空 = 一个「什么都不改」的点,组合数是 1 不是 0", () => {
    // 返回 0 的话乘积会把整批网格点抹成 0 —— 与后端 `expand_cost_grid`
    // 返回 `[{}]` 是同一条理由。
    const summary = summarizeCostGrid({});
    expect(summary.grid).toEqual({});
    expect(summary.combinations).toBe(1);
  });

  it("**取值按字符串送出,不转成数字**", () => {
    // 费率是 0.00075 这种量级,后端字段是 Decimal;经过 JS 的 number 会引入
    // 二进制浮点误差,而这个误差会一路进到成交价里。
    const summary = summarizeCostGrid({ "fee.taker_fee": "0.00075, 0.001" });
    expect(summary.grid["fee.taker_fee"]).toEqual(["0.00075", "0.001"]);
  });

  it("多个成本轴相乘", () => {
    const summary = summarizeCostGrid({
      "slippage.bps": "0, 5, 20",
      "fee.taker_fee": "0.00075, 0.002",
    });
    expect(summary.combinations).toBe(6);
  });

  it("非数字与重复取值各自报错", () => {
    expect(summarizeCostGrid({ "slippage.bps": "5, abc" }).errors["slippage.bps"]).toBeTruthy();
    expect(summarizeCostGrid({ "slippage.bps": "5, 5" }).errors["slippage.bps"]).toBeTruthy();
  });

  it("**乘积超上限时提交要被挡下**,而不是等后端 422", () => {
    // 两张网格各自合法,乘起来远超上限 —— 后端会拒,但那时用户已经填完
    // 整张表单点了提交。
    const params = { grid: {}, errors: {}, combinations: 10 };
    const costs = summarizeCostGrid({ "slippage.bps": "1,2,3,4,5,6,7,8,9,10" });
    expect(costs.combinations).toBe(10);
    expect(validateGrid(params, costs)).toContain(String(MAX_SWEEP_POINTS));
  });

  it("不传成本网格时校验行为与这个功能加入之前完全一样", () => {
    const params = { grid: {}, errors: {}, combinations: 10 };
    expect(validateGrid(params)).toBeNull();
  });
});

describe("多窗口样本外", () => {
  function metrics(overrides: Partial<PerformanceReportOut>): PerformanceReportOut {
    return {
      total_return: "0",
      sharpe: null,
      sortino: null,
      calmar: null,
      drawdown: { max_drawdown: "0" },
      ...overrides,
    } as PerformanceReportOut;
  }

  function pt(
    runId: number,
    params: Record<string, string | number | boolean>,
    sharpe: number | null,
  ): SweepPointOut {
    return {
      run_id: runId,
      start: "2026-01-01T00:00:00Z",
      end: "2026-02-01T00:00:00Z",
      status: sharpe === null ? "running" : "completed",
      progress_pct: sharpe === null ? 50 : 100,
      params,
      metrics: sharpe === null ? null : metrics({ sharpe: String(sharpe) }),
      error: null,
    };
  }

  const GRID = { lookback: [20, 40], window: ["1/3 a", "2/3 b", "3/3 c"] };

  describe("hasWindowAxis", () => {
    it("认得出窗口轴,也不会把普通参数当成它", () => {
      expect(hasWindowAxis(GRID)).toBe(true);
      expect(hasWindowAxis({ lookback: [20, 40] })).toBe(false);
    });
  });

  describe("outOfSampleRows", () => {
    it("把同一组参数的几个窗口聚成一行,逐窗口取值按网格顺序排好", () => {
      const rows = outOfSampleRows(
        [
          pt(3, { lookback: 20, window: "3/3 c" }, 0.5),
          pt(1, { lookback: 20, window: "1/3 a" }, 1.5),
          pt(2, { lookback: 20, window: "2/3 b" }, 1.0),
        ],
        GRID,
        "sharpe",
      );
      expect(rows).toHaveLength(1);
      // **顺序必须跟着 grid 走,不是跟着 points 到达的顺序。** 后端不保证
      // 点的返回顺序,按到达顺序排会让"第 2 段塌了"显示在第 3 格上。
      expect(rows[0].perWindow).toEqual([1.5, 1.0, 0.5]);
      expect(rows[0].params).toEqual({ lookback: 20 });
    });

    it("**最差的那个窗口才是这一行的产出**", () => {
      const rows = outOfSampleRows(
        [
          pt(1, { lookback: 20, window: "1/3 a" }, 2.4),
          pt(2, { lookback: 20, window: "2/3 b" }, 2.1),
          pt(3, { lookback: 20, window: "3/3 c" }, -0.8),
        ],
        GRID,
        "sharpe",
      );
      expect(rows[0].worst).toBe(-0.8);
      expect(rows[0].best).toBe(2.4);
      expect(rows[0].positiveWindows).toBe(2);
    });

    it("排序按最差窗口,不按最好也不按平均", () => {
      // A:平均 1.0 但有一段是 -2;B:三段都是 0.6。挑 A 是典型的过拟合。
      const rows = outOfSampleRows(
        [
          pt(1, { lookback: 20, window: "1/3 a" }, 3.0),
          pt(2, { lookback: 20, window: "2/3 b" }, 2.0),
          pt(3, { lookback: 20, window: "3/3 c" }, -2.0),
          pt(4, { lookback: 40, window: "1/3 a" }, 0.6),
          pt(5, { lookback: 40, window: "2/3 b" }, 0.6),
          pt(6, { lookback: 40, window: "3/3 c" }, 0.6),
        ],
        GRID,
        "sharpe",
      );
      expect(rows.map((r) => r.params.lookback)).toEqual([40, 20]);
    });

    it("越小越好的指标,最差窗口是最大的那个", () => {
      const rows = outOfSampleRows(
        [
          {
            run_id: 1, status: "completed", progress_pct: 100,
            start: "2026-01-01T00:00:00Z",
            end: "2026-02-01T00:00:00Z",
            params: { lookback: 20, window: "1/3 a" },
            metrics: metrics({ drawdown: { max_drawdown: "0.1" } as never }), error: null,
          },
          {
            run_id: 2, status: "completed", progress_pct: 100,
            start: "2026-01-01T00:00:00Z",
            end: "2026-02-01T00:00:00Z",
            params: { lookback: 20, window: "2/3 b" },
            metrics: metrics({ drawdown: { max_drawdown: "0.5" } as never }), error: null,
          },
        ],
        GRID,
        "max_drawdown",
      );
      expect(rows[0].worst).toBe(0.5);
      expect(rows[0].best).toBe(0.1);
      // 回撤没有"为正就是赚"这回事,不硬凑一个数。
      expect(rows[0].positiveWindows).toBeNull();
    });

    it("**没跑满全部窗口的行一律沉底**", () => {
      // 只跑完 1 段、那段还特别好的行,如果排在前面,读表的人会以为它最稳。
      const rows = outOfSampleRows(
        [
          pt(1, { lookback: 20, window: "1/3 a" }, 9.9),
          pt(4, { lookback: 40, window: "1/3 a" }, 0.6),
          pt(5, { lookback: 40, window: "2/3 b" }, 0.7),
          pt(6, { lookback: 40, window: "3/3 c" }, 0.6),
        ],
        GRID,
        "sharpe",
      );
      expect(rows.map((r) => r.params.lookback)).toEqual([40, 20]);
      expect(rows[1].completedWindows).toBe(1);
      expect(rows[1].perWindow).toEqual([9.9, null, null]);
    });
  });

  describe("neighbourhoods 与窗口轴", () => {
    it("**不把相邻时间窗口当成参数邻居**", () => {
      // lookback=20 在三段里分别是 1.0 / 1.0 / -5.0,而它在参数上的邻居
      // lookback=40 每段都是 1.0。若沿窗口轴迈步,第 2 段那格的"邻域最差"
      // 会被第 3 段的 -5.0 拉下去 —— 那个数量的是时间,不是参数。
      const points = [
        pt(1, { lookback: 20, window: "1/3 a" }, 1.0),
        pt(2, { lookback: 20, window: "2/3 b" }, 1.0),
        pt(3, { lookback: 20, window: "3/3 c" }, -5.0),
        pt(4, { lookback: 40, window: "1/3 a" }, 1.0),
        pt(5, { lookback: 40, window: "2/3 b" }, 1.0),
        pt(6, { lookback: 40, window: "3/3 c" }, 1.0),
      ];
      const stats = neighbourhoods(points, GRID, "sharpe");
      expect(stats.get(2)!.worstNeighbour).toBe(1.0);
      expect(stats.get(2)!.neighbourCount).toBe(1);
    });

    it("窗口仍然进坐标——不同窗口的同一组参数不能撞成同一格", () => {
      // 撞车的话 byCoord 只留得下最后一个,前面几段的邻域全变成"无邻居"。
      const points = [
        pt(1, { lookback: 20, window: "1/3 a" }, 1.0),
        pt(2, { lookback: 40, window: "1/3 a" }, 0.3),
        pt(3, { lookback: 20, window: "2/3 b" }, 2.0),
        pt(4, { lookback: 40, window: "2/3 b" }, 0.4),
      ];
      const stats = neighbourhoods(points, GRID, "sharpe");
      expect(stats.get(1)!.worstNeighbour).toBe(0.3);
      expect(stats.get(3)!.worstNeighbour).toBe(0.4);
    });
  });
});

describe("outOfSampleRows 的「纯靠运气」概率", () => {
  function metrics2(ret: number): PerformanceReportOut {
    return {
      total_return: String(ret), sharpe: null, sortino: null, calmar: null,
      drawdown: { max_drawdown: "0" },
    } as PerformanceReportOut;
  }
  function pts(grid: Record<string, number[]>, windows: string[]): SweepPointOut[] {
    const out: SweepPointOut[] = [];
    let id = 1;
    for (const [lookback, rets] of Object.entries(grid)) {
      rets.forEach((r, i) => {
        out.push({
          run_id: id++, status: "completed", progress_pct: 100,
          start: "2026-01-01T00:00:00Z",
          end: "2026-02-01T00:00:00Z",
          params: { lookback: Number(lookback), window: windows[i] },
          metrics: metrics2(r), error: null,
        });
      });
    }
    return out;
  }
  const W3 = ["1/3 a", "2/3 b", "3/3 c"];
  const GRID3 = { lookback: [10, 20], window: W3 };

  it("**基准取这批格点自己的为正比例,不是写死 0.5**", () => {
    // 两组参数、三个窗口,6 个结果全为正 → 基准 = 1.0 → 谁都不特别。
    // 长仓策略在普涨行情里本来就该多数为正,拿 0.5 当基准会把"市场涨了"
    // 误判成"策略有效"。
    const rows = outOfSampleRows(
      pts({ 10: [1, 1, 1], 20: [1, 1, 1] }, W3), GRID3, "total_return",
    );
    expect(rows.every((r) => r.chanceProbability === 1)).toBe(true);
  });

  it("同样是 3/3 为正,基准低的时候才显得难得", () => {
    // 6 个结果里只有 3 个为正 → 基准 0.5 → 3/3 的概率 = 0.125
    const rows = outOfSampleRows(
      pts({ 10: [1, 1, 1], 20: [-1, -1, -1] }, W3), GRID3, "total_return",
    );
    const winner = rows.find((r) => r.params.lookback === 10)!;
    expect(winner.positiveWindows).toBe(3);
    expect(winner.chanceProbability).toBeCloseTo(0.125, 6);
  });

  it("**实测那一组:6 段里 5 段为正,基准 0.556 → 约 11%**", () => {
    // 扫描 #11 的真实数字:18 个窗口结果里 10 个为正(p=0.556),
    // lookback=240 拿到 5/6。手算 10.9%,这里验证实现能复现同一量级。
    const W6 = ["1/6 a", "2/6 b", "3/6 c", "4/6 d", "5/6 e", "6/6 f"];
    const rows = outOfSampleRows(
      pts(
        {
          120: [8.1, 8.8, -14.4, -1.1, -6.4, 37.5],
          180: [40.9, -0.8, -10.7, -4.1, -0.5, 6.0],
          240: [39.0, 18.6, 2.7, -4.3, 33.8, 23.1],
        },
        W6,
      ),
      { lookback: [120, 180, 240], window: W6 },
      "total_return",
    );
    const best = rows.find((r) => r.params.lookback === 240)!;
    expect(best.positiveWindows).toBe(5);
    expect(best.chanceProbability).toBeGreaterThan(0.05);
    expect(best.chanceProbability).toBeLessThan(0.2);
    // 而 120(3/6)应当明显不显著。
    const meh = rows.find((r) => r.params.lookback === 120)!;
    expect(meh.chanceProbability).toBeGreaterThan(0.5);
  });

  it("窗口不足两个时算不出来,返回 null 而不是编一个数", () => {
    const W1 = ["1/1 a"];
    const rows = outOfSampleRows(
      pts({ 10: [1], 20: [-1] }, W1), { lookback: [10, 20], window: W1 }, "total_return",
    );
    expect(rows.every((r) => r.chanceProbability === null)).toBe(true);
  });

  it("越小越好的指标没有「为正」的语义,不硬算一个概率", () => {
    const rows = outOfSampleRows(pts({ 10: [1, 1, 1] }, W3), GRID3, "max_drawdown");
    expect(rows[0].chanceProbability).toBeNull();
  });
});

describe("outOfSampleRows 的「跑赢基准」口径", () => {
  function m(ret: number): PerformanceReportOut {
    return {
      total_return: String(ret), sharpe: null, sortino: null, calmar: null,
      drawdown: { max_drawdown: "0" },
    } as PerformanceReportOut;
  }
  const W = ["1/3 a", "2/3 b", "3/3 c"];
  const GRID = { lookback: [10, 20], window: W };
  function pts(grid: Record<string, number[]>): SweepPointOut[] {
    const out: SweepPointOut[] = [];
    let id = 1;
    for (const [lb, rets] of Object.entries(grid)) {
      rets.forEach((r, i) => out.push({
        run_id: id++, status: "completed", progress_pct: 100,
        start: "2026-01-01T00:00:00Z",
        end: "2026-02-01T00:00:00Z",
        params: { lookback: Number(lb), window: W[i] },
        metrics: m(r), error: null,
      }));
    }
    return out;
  }

  it("**三段全为正,但一段都没跑赢基准 —— 那就不是 alpha**", () => {
    // 实测到的形态:策略 +20/+30/+10,而同期基准 +25/+40/+15,
    // 「几段为正」是漂亮的 3/3,「跑赢基准」是 0/3。
    const bench = new Map([["1/3 a", 0.25], ["2/3 b", 0.40], ["3/3 c", 0.15]]);
    const rows = outOfSampleRows(
      pts({ 10: [20, 30, 10], 20: [21, 31, 11] }), GRID, "total_return", bench,
    );
    const r = rows.find((x) => x.params.lookback === 10)!;
    expect(r.positiveWindows).toBe(3);
    expect(r.beatWindows).toBe(0);
  });

  it("跑赢基准的段数按逐段比较,不看总和", () => {
    const bench = new Map([["1/3 a", 0.10], ["2/3 b", 0.10], ["3/3 c", 0.10]]);
    const rows = outOfSampleRows(
      pts({ 10: [30, 5, 20], 20: [1, 1, 1] }), GRID, "total_return", bench,
    );
    expect(rows.find((x) => x.params.lookback === 10)!.beatWindows).toBe(2);
    expect(rows.find((x) => x.params.lookback === 20)!.beatWindows).toBe(0);
  });

  it("**没有基准数据的窗口既不算赢也不算输**", () => {
    // 混成"没跑赢"会让缺数据看起来像策略不行。
    const bench = new Map<string, number | null>([["1/3 a", 0.10], ["2/3 b", null]]);
    const rows = outOfSampleRows(
      pts({ 10: [30, 99, 20] }), { lookback: [10], window: W }, "total_return", bench,
    );
    // 只有 1/3 a 可比(2/3 基准为 null,3/3 不在 map 里)
    expect(rows[0].beatWindows).toBe(1);
  });

  it("不给基准时退回「为正」口径,行为与之前一致", () => {
    const rows = outOfSampleRows(pts({ 10: [1, 1, 1], 20: [-1, -1, -1] }), GRID, "total_return");
    expect(rows.find((x) => x.params.lookback === 10)!.beatWindows).toBeNull();
    expect(rows.find((x) => x.params.lookback === 10)!.chanceProbability).toBeCloseTo(0.125, 6);
  });

  it("有基准时,概率按「跑赢基准」算而不是按「为正」", () => {
    // 两组各 3 段全为正 → 若按"为正"基准是 1.0,概率恒为 1;
    // 而按"跑赢基准":A 赢 3 段、B 赢 0 段 → 基准 0.5,A 是 0.125。
    const bench = new Map([["1/3 a", 0.05], ["2/3 b", 0.05], ["3/3 c", 0.05]]);
    const rows = outOfSampleRows(
      pts({ 10: [30, 30, 30], 20: [1, 1, 1] }), GRID, "total_return", bench,
    );
    const a = rows.find((x) => x.params.lookback === 10)!;
    expect(a.beatWindows).toBe(3);
    expect(a.chanceProbability).toBeCloseTo(0.125, 6);
  });
});
