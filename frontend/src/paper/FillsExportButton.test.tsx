import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { FillsExportButton } from "./FillsExportButton";
import * as apiClient from "../api/client";
import type { FillOut } from "./types";

function fills(count: number): FillOut[] {
  return Array.from({ length: count }, (_, index) => ({
    order_id: index + 1,
    symbol: "BTC/USDT:USDT",
    price: "60000",
    qty: "0.01",
    fee: "0.36",
    is_maker: false,
    realized_pnl: "0",
    ts: "2026-08-22T08:00:00Z",
  }));
}

/** 被点击的那个 <a> 的 download 属性。存字符串而不是整个元素——元素本身
 * 不在 DOM 里,测试结束后拿着它没有意义。 */
let clickedDownload: string | null = null;

beforeEach(() => {
  clickedDownload = null;
  globalThis.URL.createObjectURL = vi.fn(() => "blob:fake");
  globalThis.URL.revokeObjectURL = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
    this: HTMLAnchorElement,
  ) {
    clickedDownload = this.download;
  });
});

afterEach(() => vi.restoreAllMocks());

describe("<FillsExportButton />", () => {
  it("导出的是按区间重新拉的一份,不是屏幕上那 200 行", async () => {
    // 表格默认只取最近 200 笔。拿它当"这个月的全部成交"导出去对账,
    // 少掉的部分不会有任何提示。
    const spy = vi.spyOn(apiClient, "fetchPaperFills").mockResolvedValue(fills(3));
    render(<FillsExportButton accountId={51} />);

    fireEvent.click(screen.getByRole("button", { name: "导出 CSV" }));

    await waitFor(() => expect(spy).toHaveBeenCalled());
    expect(spy).toHaveBeenCalledWith(51, { days: 30, limit: 5000 });
  });

  it("取满上限时明说被截断了", async () => {
    // 一份被悄悄截断的对账文件比没有这个功能更糟——它看起来是完整的。
    vi.spyOn(apiClient, "fetchPaperFills").mockResolvedValue(fills(5000));
    render(<FillsExportButton accountId={51} />);

    fireEvent.click(screen.getByRole("button", { name: "导出 CSV" }));

    await waitFor(() =>
      expect(screen.getByTestId("fills-export-note")).toHaveTextContent("没有包含进来"),
    );
  });

  it("没取满时不发这个警告", async () => {
    vi.spyOn(apiClient, "fetchPaperFills").mockResolvedValue(fills(12));
    render(<FillsExportButton accountId={51} />);

    fireEvent.click(screen.getByRole("button", { name: "导出 CSV" }));

    await waitFor(() =>
      expect(screen.getByTestId("fills-export-note")).toHaveTextContent("已导出 12 笔。"),
    );
    expect(screen.getByTestId("fills-export-note")).not.toHaveTextContent("没有包含进来");
  });

  it("区间切换会传给后端,而不是只改了个标签", async () => {
    const spy = vi.spyOn(apiClient, "fetchPaperFills").mockResolvedValue(fills(1));
    render(<FillsExportButton accountId={51} />);

    fireEvent.change(screen.getByLabelText("导出区间"), { target: { value: "365" } });
    fireEvent.click(screen.getByRole("button", { name: "导出 CSV" }));

    await waitFor(() => expect(spy).toHaveBeenCalledWith(51, { days: 365, limit: 5000 }));
  });

  it("没有成交时不下载一个只有表头的空文件", async () => {
    vi.spyOn(apiClient, "fetchPaperFills").mockResolvedValue([]);
    render(<FillsExportButton accountId={51} />);

    fireEvent.click(screen.getByRole("button", { name: "导出 CSV" }));

    await waitFor(() =>
      expect(screen.getByTestId("fills-export-note")).toHaveTextContent("没有成交"),
    );
    expect(clickedDownload).toBeNull();
  });

  it("文件名带上账户与区间", async () => {
    vi.spyOn(apiClient, "fetchPaperFills").mockResolvedValue(fills(2));
    render(<FillsExportButton accountId={51} />);

    fireEvent.click(screen.getByRole("button", { name: "导出 CSV" }));

    await waitFor(() => expect(clickedDownload).not.toBeNull());
    expect(clickedDownload).toMatch(/^fills-account51-30d-\d{4}-\d{2}-\d{2}\.csv$/);
  });

  it("请求失败时说出来,而不是静悄悄什么都没发生", async () => {
    vi.spyOn(apiClient, "fetchPaperFills").mockRejectedValue(new Error("网络错误"));
    render(<FillsExportButton accountId={51} />);

    fireEvent.click(screen.getByRole("button", { name: "导出 CSV" }));

    await waitFor(() =>
      expect(screen.getByTestId("fills-export-note")).toHaveTextContent("导出失败:网络错误"),
    );
    // 失败之后按钮必须能再点一次。
    expect(screen.getByRole("button", { name: "导出 CSV" })).not.toBeDisabled();
  });
});
