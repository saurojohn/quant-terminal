import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { paperAccountWebSocketUrl } from "../api/client";

/** 订阅 `/ws/paper/{accountId}`——与 `market/useMarketSocket.ts` 的全局
 * 多路复用频道不同,这条 WS 一个连接就对应一个账户,不需要订阅协议,
 * 收到什么事件就让对应的 React Query 缓存失效,交给下一次 useQuery 自然
 * 重新拉取最新值,而不是自己在这里拼装状态。
 *
 * 断线自动重连(固定 2s 退避),与 `useMarketSocket` 同一约定。
 */
export function usePaperAccountSocket(accountId: number | null): void {
  const queryClient = useQueryClient();

  useEffect(() => {
    if (accountId === null) return;
    const id = accountId; // 缩窄成非 null 的局部变量——闭包里 TS 不会记住上面的判空

    let cancelled = false;
    let ws: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;

    function invalidateAll(): void {
      void queryClient.invalidateQueries({ queryKey: ["paper-account", id] });
      void queryClient.invalidateQueries({ queryKey: ["paper-positions", id] });
      void queryClient.invalidateQueries({ queryKey: ["paper-pending-orders", id] });
      void queryClient.invalidateQueries({ queryKey: ["paper-fills", id] });
      void queryClient.invalidateQueries({ queryKey: ["paper-funding", id] });
    }

    function connect(): void {
      if (cancelled) return;
      const socket = new WebSocket(paperAccountWebSocketUrl(id));
      ws = socket;

      socket.onmessage = () => {
        // 不必按 payload 类型分流——fill/position/liquidation/funding
        // 无论哪一种,受影响的都是这一整组账户相关的查询,分开处理只是
        // 徒增复杂度,换不来任何精度上的好处。
        invalidateAll();
      };

      socket.onclose = () => {
        if (cancelled) return;
        reconnectTimer = setTimeout(connect, 2000);
      };
    }

    connect();
    return () => {
      cancelled = true;
      clearTimeout(reconnectTimer);
      ws?.close();
      ws = null;
    };
  }, [accountId, queryClient]);
}
