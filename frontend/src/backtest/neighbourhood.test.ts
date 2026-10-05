import { describe, expect, it } from "vitest";
import { neighbourhoods, sortByWorstNeighbour, sortPoints } from "./sweepGrid";
import type { SweepPointOut } from "./types";

/** 只填这几条测试用得到的字段;`metricValue` 走的是 metrics.sharpe。 */
function point(runId: number, params: Record<string, number>, sharpe: number | null): SweepPointOut {
  return {
    run_id: runId,
    start: "2026-01-01T00:00:00Z",
    end: "2026-02-01T00:00:00Z",
    status: sharpe === null ? "failed" : "completed",
    progress_pct: 100,
    params,
    metrics: sharpe === null ? null : ({ sharpe: String(sharpe) } as never),
    error: null,
  };
}

const GRID = { lookback: [10, 20, 30, 40, 50] };

describe("邻域稳健性", () => {
  it("**尖峰与高原:自己一样高,邻居决定谁能用**", () => {
    // 这是整件事的意义。两格自身夏普都是 1.8:
    //   lookback=20 的邻居是 0.2 / 0.2 —— 噪声里的一根刺
    //   lookback=40 的邻居是 1.7 / 1.7 —— 高原
    // 现在的表按自身指标排序,这两格并列在最前面,分不出来。
    const points = [
      point(1, { lookback: 10 }, 0.2),
      point(2, { lookback: 20 }, 1.8), // 尖峰
      point(3, { lookback: 30 }, 1.7),
      point(4, { lookback: 40 }, 1.8), // 高原
      point(5, { lookback: 50 }, 1.7),
    ];
    const stats = neighbourhoods(points, GRID, "sharpe");
    expect(stats.get(2)!.own).toBe(stats.get(4)!.own); // 自身一样高
    expect(stats.get(2)!.worstNeighbour).toBe(0.2); // 挪一格掉到 0.2
    expect(stats.get(4)!.worstNeighbour).toBe(1.7); // 挪一格还有 1.7
  });

  it("按邻域最差排序,高原会排到尖峰前面", () => {
    // **断言的是相对次序,不是「谁是第一」。** 紧挨着尖峰的那个边缘格
    // 会继承尖峰那个高值(它唯一的邻居就是尖峰),这是边缘格只有一个
    // 邻居的必然结果、不是判据出错——所以钉住"高原排在尖峰前面"这个
    // 真正的主张,而不是一个会被边缘效应打乱的绝对名次。
    const points = [
      point(1, { lookback: 10 }, 0.1),
      point(2, { lookback: 20 }, 1.4), // 高原:邻居 0.1 / 1.5
      point(3, { lookback: 30 }, 1.5), // 高原:邻居 1.4 / 1.9 → 最差 1.4
      point(4, { lookback: 40 }, 1.9), // 尖峰:邻居 1.5 / 0.1 → 最差 0.1
      point(5, { lookback: 50 }, 0.1),
    ];
    // 按自身排,尖峰是第一
    expect(sortPoints(points, "sharpe")[0].run_id).toBe(4);

    const byWorst = sortByWorstNeighbour(points, GRID, "sharpe");
    const rank = (id: number) => byWorst.findIndex((p) => p.run_id === id);
    expect(rank(3)).toBeLessThan(rank(4)); // 高原排在尖峰前面
  });

  it("**边缘格的邻居更少,所以它排在前面时证据也更少**", () => {
    // 这是这个判据的一个真实解读陷阱,也是我自己算错过的地方:一个只有
    // 一个邻居的边缘格,只要那个邻居不错就能排到最前,而内部格要两个
    // 邻居都不错才行。判据本身不该替用户加权(那是凭空发明一个权重),
    // 但 `neighbourCount` 必须暴露出来,界面上要显示。
    const points = [
      point(1, { lookback: 10 }, 1.0), // 边缘,唯一的邻居是 1.5
      point(2, { lookback: 20 }, 1.5),
      point(3, { lookback: 30 }, 1.4),
      point(4, { lookback: 40 }, 1.4),
      point(5, { lookback: 50 }, 1.4),
    ];
    const stats = neighbourhoods(points, GRID, "sharpe");
    expect(stats.get(1)!.worstNeighbour).toBe(1.5);
    expect(stats.get(1)!.neighbourCount).toBe(1);
    expect(stats.get(2)!.worstNeighbour).toBe(1.0);
    expect(stats.get(2)!.neighbourCount).toBe(2);
    // 边缘格确实排到了最前 —— 判据如此,所以界面必须把邻居数一起显示。
    expect(sortByWorstNeighbour(points, GRID, "sharpe")[0].run_id).toBe(1);
  });

  it("边缘格只有一个邻居,照样算得出来", () => {
    const points = [
      point(1, { lookback: 10 }, 1.0),
      point(2, { lookback: 20 }, 0.5),
      point(3, { lookback: 30 }, 0.5),
      point(4, { lookback: 40 }, 0.5),
      point(5, { lookback: 50 }, 0.5),
    ];
    const stats = neighbourhoods(points, GRID, "sharpe");
    expect(stats.get(1)!.neighbourCount).toBe(1);
    expect(stats.get(1)!.worstNeighbour).toBe(0.5);
    expect(stats.get(2)!.neighbourCount).toBe(2);
  });

  it("**跑失败/没跑完的格不参与邻域统计** —— 一个还在跑的格子既不该拉低也不该抬高邻居", () => {
    const points = [
      point(1, { lookback: 10 }, 1.0),
      point(2, { lookback: 20 }, 1.0),
      point(3, { lookback: 30 }, null), // 失败
      point(4, { lookback: 40 }, 1.0),
      point(5, { lookback: 50 }, 1.0),
    ];
    const stats = neighbourhoods(points, GRID, "sharpe");
    // 2 的邻居是 1(1.0) 与 3(缺失) → 只剩一个有效邻居
    expect(stats.get(2)!.neighbourCount).toBe(1);
    expect(stats.get(2)!.worstNeighbour).toBe(1.0);
    // 3 自己没数值,但它的邻居 2 和 4 都有
    expect(stats.get(3)!.own).toBeNull();
    expect(stats.get(3)!.neighbourCount).toBe(2);
  });

  it("二维网格:邻居是各轴 ±1,不是对角线", () => {
    const grid = { a: [1, 2, 3], b: [10, 20, 30] };
    const points = [
      point(1, { a: 2, b: 20 }, 1.0), // 中心
      point(2, { a: 1, b: 20 }, 0.9), // 左
      point(3, { a: 3, b: 20 }, 0.8), // 右
      point(4, { a: 2, b: 10 }, 0.7), // 下
      point(5, { a: 2, b: 30 }, 0.6), // 上
      point(6, { a: 1, b: 10 }, -5.0), // 对角线,不该参与
    ];
    const stats = neighbourhoods(points, grid, "sharpe");
    expect(stats.get(1)!.neighbourCount).toBe(4);
    expect(stats.get(1)!.worstNeighbour).toBe(0.6);
  });

  it("单格扫描不炸,只是没有邻居", () => {
    const stats = neighbourhoods([point(1, { lookback: 10 }, 1.0)], { lookback: [10] }, "sharpe");
    expect(stats.get(1)!.neighbourCount).toBe(0);
    expect(stats.get(1)!.worstNeighbour).toBeNull();
  });

  it("回撤这类「越小越好」的指标,排序方向要跟着反过来", () => {
    const grid = { lookback: [10, 20, 30] };
    const points = [
      point(1, { lookback: 10 }, 0),
      point(2, { lookback: 20 }, 0),
      point(3, { lookback: 30 }, 0),
    ];
    // 用 max_drawdown 走 metrics.drawdown.max_drawdown 这条路径
    const dd = points.map((p, i) => ({
      ...p,
      metrics: { drawdown: { max_drawdown: String([0.1, 0.5, 0.2][i]) } } as never,
    }));
    const byWorst = sortByWorstNeighbour(dd, grid, "max_drawdown");
    // 2 的邻居是 0.1 与 0.2,最差(最大)是 0.2;1 的邻居只有 0.5
    expect(byWorst[0].run_id).toBe(2);
  });
});
