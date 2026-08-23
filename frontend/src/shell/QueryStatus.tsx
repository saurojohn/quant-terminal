import type { UseQueryResult } from "@tanstack/react-query";
import { useStalenessTick } from "./useStalenessTick";
import "./QueryStatus.css";

function ageText(updatedAt: number): string {
  const seconds = Math.max(0, Math.round((Date.now() - updatedAt) / 1000));
  if (seconds < 60) return `${seconds} 秒前`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} 分钟前`;
  return `${Math.round(seconds / 3600)} 小时前`;
}


export function QueryStatus({
  query,
  noun,
  compact = false,
  staleAfterMs,
}: {
  query: Pick<
    UseQueryResult,
    "isLoading" | "isError" | "error" | "dataUpdatedAt" | "fetchStatus"
  > & { data?: unknown };
  /** 出错时说"无法加载{noun}",填名词,比如「持仓」。 */
  noun: string;
  /** 挤在表头旁边时用紧凑样式。 */
  compact?: boolean;
  /** 距离上次成功超过这么久就算停更,**不管库把当前状态叫什么**。
   *
   * 轮询面板填 3 倍左右的轮询间隔:偶尔漏一拍是正常的,连着三拍没成功
   * 就不正常了。这条是最可靠的判据——`isError` 和 `paused` 都依赖库对失败
   * 的归类,而实测里同一次后端宕机,不同查询落在不同状态上(有的 error、
   * 有的 paused、有的在 fetching 与 idle 之间循环,状态栏因此一直显示 ok)。
   * "多久没成功刷新过"不依赖任何一种归类。
   */
  staleAfterMs?: number;
}) {
  useStalenessTick(staleAfterMs !== undefined);

  // 冻住(paused)、失败(error)、或者干脆就是很久没成功过——对用户是同一
  // 件事:数字不再更新了。
  const tooOld =
    staleAfterMs !== undefined &&
    query.dataUpdatedAt > 0 &&
    Date.now() - query.dataUpdatedAt > staleAfterMs;
  const frozen = query.isError || query.fetchStatus === "paused" || tooOld;

  if (query.isLoading && !frozen) {
    return <p className={cls("qs-loading", compact)}>加载中…</p>;
  }
  if (!frozen) return null;

  const message =
    (query.error as Error | null)?.message ??
    (query.fetchStatus === "paused" ? "连接不上后端" : "刷新已停止");

  // 没有旧数据可显示 —— 面板本来就是空的,直接说取不到。
  if (query.data === undefined) {
    return (
      <p className={cls("qs-error", compact)} data-testid="query-error">
        无法加载{noun}:{message}
      </p>
    );
  }

  // **有旧数据。** 下面那些数字还在,但它们已经不是当前值了。
  return (
    <p className={cls("qs-stale", compact)} data-testid="query-stale">
      ⚠ {noun}已停止更新(最后一次成功于 {ageText(query.dataUpdatedAt)})——
      下面显示的不是当前值。{message}
    </p>
  );
}

function cls(base: string, compact: boolean): string {
  return compact ? `${base} qs-compact` : base;
}
