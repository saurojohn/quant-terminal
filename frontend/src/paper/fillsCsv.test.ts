import { describe, expect, it } from "vitest";
import { buildFillsCsv, fillsCsvFilename, plainDecimal } from "./fillsCsv";
import type { FillOut } from "./types";

function fill(overrides: Partial<FillOut> = {}): FillOut {
  return {
    order_id: 1,
    symbol: "BTC/USDT:USDT",
    price: "60000.5",
    qty: "0.01",
    fee: "0.36",
    is_maker: false,
    realized_pnl: "0",
    ts: "2026-08-22T08:00:00Z",
    ...overrides,
  };
}

function cells(csv: string, row: number): string[] {
  return csv.replace(/^﻿/, "").split("\r\n")[row].split(",");
}

describe("buildFillsCsv", () => {
  it("原样写出 Decimal 字符串,不过 Number()", () => {
    // 这份文件的用途就是"精确到分"的核对。0.000000015 过一遍 JS float
    // 就再也回不来了,而且错得毫无痕迹。
    const csv = buildFillsCsv([fill({ qty: "0.000000015", price: "60000.123456789" })]);
    expect(csv).toContain("0.000000015");
    expect(csv).toContain("60000.123456789");
  });

  it("保留尾随零——0.10 和 0.1 在对账时是同一个数,但看起来不是", () => {
    const csv = buildFillsCsv([fill({ fee: "0.10", realized_pnl: "-12.00" })]);
    expect(cells(csv, 1)).toContain("0.10");
    expect(cells(csv, 1)).toContain("-12.00");
  });

  it("带 UTF-8 BOM,否则 Excel 把中文表头读成乱码", () => {
    expect(buildFillsCsv([])).toMatch(/^﻿/);
  });

  it("没有成交时仍然写出表头,而不是一个空文件", () => {
    // 空文件会让人以为是导出失败了。
    const csv = buildFillsCsv([]);
    expect(cells(csv, 0)[0]).toBe("时间(UTC)");
  });

  it("负数不加引号前缀,否则整列在 Excel 里没法求和", () => {
    // "凡是 = + - @ 开头就加 ' 前缀"这种一刀切的防注入写法,会把亏损、
    // maker 返佣、付出的资金费全部变成文本。
    const csv = buildFillsCsv([fill({ realized_pnl: "-77.30", fee: "-0.05" })]);
    expect(cells(csv, 1)).toContain("-77.30");
    expect(cells(csv, 1)).toContain("-0.05");
    expect(csv).not.toContain("'-77.30");
  });

  it("文本列挡住 Excel 公式注入", () => {
    // symbol 的内容来自交易所,不是我们生成的。
    const csv = buildFillsCsv([fill({ symbol: "=1+1" })]);
    expect(csv).toContain("'=1+1");
  });

  it("含逗号或引号的字段按 RFC 4180 转义", () => {
    const csv = buildFillsCsv([fill({ symbol: 'A,B"C' })]);
    expect(csv).toContain('"A,B""C"');
  });

  it("方向由 qty 的符号决定", () => {
    expect(cells(buildFillsCsv([fill({ qty: "0.01" })]), 1)).toContain("买入");
    expect(cells(buildFillsCsv([fill({ qty: "-0.01" })]), 1)).toContain("卖出");
  });

  it("用 CRLF 分行并以换行结尾", () => {
    const csv = buildFillsCsv([fill(), fill({ order_id: 2 })]);
    expect(csv.split("\r\n")).toHaveLength(4); // 表头 + 2 行 + 末尾空串
    expect(csv.endsWith("\r\n")).toBe(true);
  });

  it("数字列里不留科学计数法", () => {
    const csv = buildFillsCsv([fill({ realized_pnl: "0E-8", qty: "15E-8" })]);
    expect(csv).not.toMatch(/E-\d/);
    expect(cells(csv, 1)).toContain("0.00000000");
  });

  it("列数与表头一致", () => {
    const csv = buildFillsCsv([fill()]);
    expect(cells(csv, 1)).toHaveLength(cells(csv, 0).length);
  });
});

describe("plainDecimal", () => {
  it("展开 Python Decimal 的零——真实数据里就是这样的", () => {
    // 账户 51 导出来的"已实现盈亏"列原本整列都是 0E-8。
    expect(plainDecimal("0E-8")).toBe("0.00000000");
  });

  it("负指数把小数点往左移", () => {
    expect(plainDecimal("1.5E-3")).toBe("0.0015");
    expect(plainDecimal("15E-8")).toBe("0.00000015");
  });

  it("正指数往右移,不足的位补零", () => {
    expect(plainDecimal("1.5E+3")).toBe("1500");
    expect(plainDecimal("2E2")).toBe("200");
  });

  it("保留符号", () => {
    expect(plainDecimal("-1E-2")).toBe("-0.01");
  });

  it("普通小数原样返回,连尾随零都不动", () => {
    expect(plainDecimal("2600.00000000")).toBe("2600.00000000");
    expect(plainDecimal("-77.30")).toBe("-77.30");
    expect(plainDecimal("0")).toBe("0");
  });

  it("不走 float——这正是这个模块存在的理由", () => {
    // Number("0.1000000000000000055") 会把它变成 0.1。
    expect(plainDecimal("0.1000000000000000055")).toBe("0.1000000000000000055");
    expect(plainDecimal("1000000000000000000000E-3")).toBe("1000000000000000000.000");
  });
});

describe("fillsCsvFilename", () => {
  it("带上账户与区间——下载文件夹里 fills(3).csv 是分不出来的", () => {
    expect(fillsCsvFilename(51, 30, new Date("2026-08-22T14:00:00Z"))).toBe(
      "fills-account51-30d-2026-08-22.csv",
    );
  });
});
