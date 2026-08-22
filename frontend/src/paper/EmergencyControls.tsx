import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { emergencyCloseAll, emergencyStopAll } from "../api/client";
import type { EmergencyCloseAllOut } from "./types";
import "./EmergencyControls.css";

/** 紧急停止与紧急平仓。
 *
 * **熔断不平仓。** 系统里的 kill switch 只设一个标志位,它阻止*下一次*调仓,
 * 而此刻的持仓原封不动地留在交易所。在这个组件之前,唯一的逃生路径是逐个
 * 账户取消勾选"启用自动调仓"、再逐笔手动下平仓单——凌晨三点做这件事不现实。
 *
 * **两个按钮刻意分开、样式也不同**,因为可逆性完全不同:
 *
 *   - 停止自动调仓:完全可逆,重新勾选即可恢复,仓位一动不动 → 直接执行。
 *   - 平掉全部持仓:不可逆,会真实实现浮亏、付手续费与滑点 → 二次确认。
 *
 * 把它们绑在一个按钮上,等于让"我先停下来想想"这个最常见的意图必须付出
 * 平仓的代价。
 */
export function EmergencyControls({ accountId }: { accountId: number }) {
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const [closeResult, setCloseResult] = useState<EmergencyCloseAllOut | null>(null);

  const stopAll = useMutation({
    mutationFn: emergencyStopAll,
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["auto-trade"] }),
  });

  const closeAll = useMutation({
    mutationFn: () => emergencyCloseAll(accountId),
    onSuccess: (result) => {
      setCloseResult(result);
      setConfirming(false);
      // 平完之后持仓/挂单/账户概览全都变了,一次性让它们重新取。
      void queryClient.invalidateQueries();
    },
  });

  return (
    <section className="emergency-controls" data-testid="emergency-controls">
      <h3>紧急操作</h3>

      <div className="emergency-controls-row">
        <button
          type="button"
          className="emergency-stop"
          disabled={stopAll.isPending}
          onClick={() => stopAll.mutate()}
        >
          {stopAll.isPending ? "停止中…" : "停止全部账户的自动调仓"}
        </button>
        <span className="emergency-hint">可逆,不动任何仓位</span>
      </div>

      {stopAll.isSuccess && (
        <p className="emergency-note" data-testid="stop-all-result">
          {stopAll.data.stopped_account_ids.length === 0
            ? "没有正在运行的自动调仓。"
            : `已停止 ${stopAll.data.stopped_account_ids.length} 个账户的自动调仓。`}
          {stopAll.data.note}
        </p>
      )}

      <div className="emergency-controls-row">
        {confirming ? (
          <>
            <button
              type="button"
              className="emergency-close emergency-close--confirm"
              disabled={closeAll.isPending}
              onClick={() => closeAll.mutate()}
            >
              {closeAll.isPending ? "平仓中…" : "确认平掉本账户全部持仓"}
            </button>
            <button
              type="button"
              className="emergency-cancel"
              onClick={() => setConfirming(false)}
            >
              取消
            </button>
          </>
        ) : (
          <button
            type="button"
            className="emergency-close"
            onClick={() => setConfirming(true)}
          >
            平掉本账户全部持仓
          </button>
        )}
        <span className="emergency-hint emergency-hint--danger">
          不可逆:撤掉全部挂单,并按市价平掉所有持仓
        </span>
      </div>

      {closeResult && (
        <div className="emergency-note" data-testid="close-all-result">
          <p>
            撤单 {closeResult.cancelled_orders.length} 笔,平仓
            {closeResult.closed.length} 笔
            {closeResult.failed.length > 0 && `,失败 ${closeResult.failed.length} 笔`}。
          </p>
          {/* **市价单发出 ≠ 已经成交。** 直接宣布"已平"会让人不去核对,
              而流动性差的合约上这两件事可以差很远。 */}
          <p>{closeResult.note}</p>
          {closeResult.failed.length > 0 && (
            <ul className="emergency-failed">
              {closeResult.failed.map((f) => (
                <li key={f.symbol}>
                  {f.symbol}:{f.error}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {(stopAll.isError || closeAll.isError) && (
        <p className="emergency-note emergency-note--error">
          {((stopAll.error ?? closeAll.error) as Error).message}
        </p>
      )}
    </section>
  );
}
