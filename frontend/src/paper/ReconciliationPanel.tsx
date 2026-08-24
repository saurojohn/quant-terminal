import { useState } from "react";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "../shell/usePanelVisibility";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { acknowledgeReconciliationBreak, fetchReconciliationBreaks } from "../api/client";
import { num } from "./format";
import type { ReconciliationBreakOut } from "./types";
import "./ReconciliationPanel.css";

/** 对账差异台账。
 *
 * **本地成交流水累加出来的持仓,和交易所的真实持仓对不上。** 差额说明有仓位
 * 变化没经过本系统——交易所侧强平/ADL,或者你自己在交易所 App 上手工平了仓。
 * 那笔变化不会产生任何本地成交记录,于是流水里留下一个**永久的**缺口:盈亏
 * 归因、税务记录、"这个策略到底赚没赚"全都建立在那份流水上。
 *
 * 核销做的是"我查过了、认了",**不修改任何财务数据**——没人知道那笔缺失的
 * 变化是什么价格、什么手续费、什么时间发生的,凭空补一行成交就是编造账目。
 */
function ago(iso: string): string {
  const hours = (Date.now() - new Date(iso).getTime()) / 3_600_000;
  if (hours < 1) return "不到 1 小时";
  if (hours < 48) return `${Math.floor(hours)} 小时`;
  return `${Math.floor(hours / 24)} 天`;
}

function BreakRow({
  row,
  accountId,
  onDone,
}: {
  row: ReconciliationBreakOut;
  accountId: number;
  onDone: () => void;
}) {
  const [note, setNote] = useState("");
  const mutation = useMutation({
    mutationFn: () => acknowledgeReconciliationBreak(accountId, row.id, note),
    onSuccess: onDone,
  });
  const isOpen = row.resolved_at === null;

  return (
    <tr className={isOpen ? "recon-row--open" : undefined} data-testid="recon-row">
      <td className="recon-symbol">{row.symbol}</td>
      <td>{num(row.local_qty, 4)}</td>
      <td>{num(row.remote_qty, 4)}</td>
      <td className="recon-delta">{num(row.delta, 4)}</td>
      {/* 「从什么时候开始对不上」直接圈定了要去交易所翻哪一段流水,
          比「最后一次看到」有用得多,所以放在前面。 */}
      <td title={new Date(row.first_seen_at).toLocaleString()}>{ago(row.first_seen_at)}前</td>
      <td className="recon-action">
        {isOpen ? (
          <>
            <input
              type="text"
              aria-label={`${row.symbol} 核销说明`}
              placeholder="查下来是什么原因?"
              value={note}
              onChange={(event) => setNote(event.target.value)}
              disabled={mutation.isPending}
            />
            <button
              type="button"
              onClick={() => mutation.mutate()}
              // 说明必填:一条没写理由的核销在台账上等于没有——三个月后
              // 没人记得当初为什么认了它,而台账的全部意义就在那个时候。
              disabled={note.trim() === "" || mutation.isPending}
            >
              核销
            </button>
            {mutation.isError && (
              <span className="recon-error">{(mutation.error as Error).message}</span>
            )}
          </>
        ) : (
          <span className="recon-resolved">
            {row.resolution === "acknowledged" ? "已核销" : "已自行消失"}
            {row.resolution_note ? `:${row.resolution_note}` : ""}
          </span>
        )}
      </td>
    </tr>
  );
}

export function ReconciliationPanel({ accountId }: { accountId: number }) {
  const queryClient = useQueryClient();
  const [showResolved, setShowResolved] = useState(false);
  const query = useQuery({
    queryKey: ["reconciliation-breaks", accountId, showResolved],
    queryFn: () => fetchReconciliationBreaks(accountId, !showResolved),
    refetchInterval: useVisibleRefetchInterval(60_000),
  });
  useRefetchOnBecomingVisible(query.refetch);

  const invalidate = () =>
    void queryClient.invalidateQueries({ queryKey: ["reconciliation-breaks", accountId] });

  if (query.isLoading) return <p className="recon-status">正在加载对账台账…</p>;
  if (query.isError) {
    return (
      <p className="recon-status recon-status--error">
        无法加载对账台账:{(query.error as Error).message}
      </p>
    );
  }

  const rows = query.data ?? [];
  const openCount = rows.filter((row) => row.resolved_at === null).length;

  return (
    <section className="recon-panel" data-testid="recon-panel">
      <div className="recon-header">
        <h3>
          对账差异
          {openCount > 0 && (
            <span className="recon-badge" data-testid="recon-badge">
              {openCount}
            </span>
          )}
        </h3>
        <label className="recon-toggle">
          <input
            type="checkbox"
            checked={showResolved}
            onChange={(event) => setShowResolved(event.target.checked)}
          />
          显示已处理的
        </label>
      </div>

      {rows.length === 0 ? (
        <p className="recon-status">
          {showResolved ? "台账是空的。" : "没有未处理的差异——本地成交流水与交易所持仓一致。"}
        </p>
      ) : (
        <>
          <p className="recon-explainer">
            本地成交流水累加出来的持仓与交易所对不上,说明有仓位变化没经过本系统
            (交易所侧强平/ADL、或在交易所端手工交易)。
            <strong>核销只是记录"人看过、认了",不会补上缺失的成交</strong>
            ——没人知道那笔变化的价格和手续费,补一行就是编造账目。
          </p>
          <div className="recon-table-wrap">
            <table className="recon-table">
              <thead>
                <tr>
                  <th>合约</th>
                  <th>本地流水</th>
                  <th>交易所</th>
                  <th>差额</th>
                  <th>始于</th>
                  <th>处理</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <BreakRow key={row.id} row={row} accountId={accountId} onDone={invalidate} />
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}
