import { useEffect, useRef } from "react";
import { marketWebSocketUrl } from "../api/client";
import { instrumentKey } from "./types";
import { usePriceStore } from "./priceStore";

interface MarketPricePush {
  type: "mark_price";
  exchange: string;
  symbol: string;
  mark_price: string;
  ts: string;
}

function isMarketPricePush(msg: unknown): msg is MarketPricePush {
  return (
    typeof msg === "object" &&
    msg !== null &&
    (msg as Record<string, unknown>).type === "mark_price" &&
    typeof (msg as Record<string, unknown>).exchange === "string" &&
    typeof (msg as Record<string, unknown>).symbol === "string" &&
    typeof (msg as Record<string, unknown>).mark_price === "string"
  );
}

/** 两个 (exchange, symbol) 集合之间的订阅差集。抽成纯函数是为了不依赖真实
 * WebSocket 就能测——列表增删标的时"该订阅什么、该退订什么"是纯粹的集合运算,
 * 混进 useEffect 里会让这部分逻辑没法在不起真实连接的情况下验证。 */
export function diffSubscriptions(
  prevKeys: ReadonlySet<string>,
  nextKeys: ReadonlySet<string>,
): { toSubscribe: string[]; toUnsubscribe: string[] } {
  const toSubscribe = [...nextKeys].filter((k) => !prevKeys.has(k));
  const toUnsubscribe = [...prevKeys].filter((k) => !nextKeys.has(k));
  return { toSubscribe, toUnsubscribe };
}

function subscribeMessage(action: "subscribe" | "unsubscribe", key: string): string {
  const [exchange, symbol] = key.split(/:(.*)/s); // symbol 本身含冒号(如 "BTC/USDT:USDT")
  return JSON.stringify({ action, channel: "mark_price", exchange, symbol });
}

/** 维护到 `/ws/market` 的单条连接,按当前列表订阅 mark_price 频道,
 * 并把推送写入 `priceStore`。断线自动重连(固定 2s 退避)。
 *
 * **连接生命周期与订阅内容分成两个独立的 effect**:列表因搜索/筛选变化时
 * 只需要增量订阅/退订,不该把整条 WebSocket 连接关掉重开——那会丢掉
 * 其他仍在订阅中的合约的推送,造成不必要的数据空窗。
 */
export function useMarketSocket(instruments: { exchange: string; symbol: string }[]): void {
  const socketRef = useRef<WebSocket | null>(null);
  const subscribedRef = useRef<Set<string>>(new Set());
  const keys = instruments.map((i) => instrumentKey(i.exchange, i.symbol));
  // 依赖数组用拼接字符串而非数组本身:数组每次渲染都是新引用,会让 effect
  // 每次都重跑;拼接后的字符串只在集合的**内容**变化时才变。
  const keysSignature = keys.join(",");
  const keysRef = useRef<string[]>(keys);
  keysRef.current = keys;

  const syncSubscriptions = (): void => {
    const ws = socketRef.current;
    if (ws === null || ws.readyState !== WebSocket.OPEN) return;
    const nextKeys = new Set(keysRef.current);
    const { toSubscribe, toUnsubscribe } = diffSubscriptions(subscribedRef.current, nextKeys);
    for (const key of toSubscribe) ws.send(subscribeMessage("subscribe", key));
    for (const key of toUnsubscribe) ws.send(subscribeMessage("unsubscribe", key));
    subscribedRef.current = nextKeys;
  };

  // 连接生命周期:只在挂载/卸载时建立与关闭,不随列表内容变化重连。
  useEffect(() => {
    let cancelled = false;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;

    function connect(): void {
      if (cancelled) return;
      const ws = new WebSocket(marketWebSocketUrl());
      socketRef.current = ws;

      ws.onopen = () => {
        // 重连后订阅状态从零开始——服务端不记得断线前订阅过什么。
        subscribedRef.current = new Set();
        syncSubscriptions();
      };

      ws.onmessage = (event: MessageEvent<string>) => {
        let msg: unknown;
        try {
          msg = JSON.parse(event.data);
        } catch {
          return;
        }
        if (isMarketPricePush(msg)) {
          usePriceStore
            .getState()
            .update(instrumentKey(msg.exchange, msg.symbol), msg.mark_price, msg.ts);
        }
      };

      ws.onclose = () => {
        if (cancelled) return;
        reconnectTimer = setTimeout(connect, 2000);
      };
    }

    connect();
    return () => {
      cancelled = true;
      clearTimeout(reconnectTimer);
      socketRef.current?.close();
      socketRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在挂载/卸载时跑,内容变化走下面那个 effect
  }, []);

  // 订阅内容:随列表变化增量同步,不触碰连接本身。
  useEffect(() => {
    syncSubscriptions();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- keysSignature 就是刻意的浅比较依赖
  }, [keysSignature]);
}
