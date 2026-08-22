/** URL 与界面状态的互相翻译(纯函数)。
 *
 * **此前整个应用都停在 `/`。** 当前在哪个模块、看的哪个合约、选的哪个账户,
 * 全在 `useState` 里,于是:刷新永远回到"行情";浏览器后退键直接退出应用;
 * 想把"这个回测"发给自己手机上看,只能发一个首页链接再手动点四下。
 *
 * **用 hash 而不是 pathname。** `#/paper` 这种形式在任何静态托管上都能直接
 * 工作;`/paper` 那种要求服务端把所有未知路径回落到 `index.html`,而这个
 * 终端是自托管的、部署方式不固定(vite dev / nginx / 直接开文件都有可能),
 * 不该为了 URL 好看一点就引入一条静默的部署前提——配错了的表现是刷新后
 * 404,而且只在生产环境出现。
 *
 * **没有引入路由库。** 七个标签页、两三个查询参数,`react-router` 那套
 * 嵌套路由/loader/懒加载解决的问题这里一个都不存在。
 */

export const VIEWS = [
  "market",
  "backtest",
  "paper",
  "universe",
  "screener",
  "factor",
  "models",
] as const;

export type View = (typeof VIEWS)[number];

export const DEFAULT_VIEW: View = "market";

export interface Route {
  view: View;
  /** 合约标识,形如 `gateio:BTC/USDT:USDT`。 */
  symbol: string | null;
  accountId: number | null;
}

function isView(value: string): value is View {
  return (VIEWS as readonly string[]).includes(value);
}

/** 从 `location.hash` 解析出界面状态。
 *
 * **认不出来的一律回落到默认视图,不抛异常。** URL 是用户可以随手编辑的
 * 输入,一个手抖删掉一个字母的链接不该换来白屏。
 */
export function parseRoute(hash: string): Route {
  const raw = hash.replace(/^#\/?/, "");
  const [path, queryString = ""] = raw.split("?");
  const params = new URLSearchParams(queryString);

  const accountText = params.get("account");
  // `Number("")` 是 0,`Number("abc")` 是 NaN——两者都不是合法账户 id,
  // 但只有后者长得像错误。统一按"没给"处理。
  const accountId = accountText !== null && /^\d+$/.test(accountText) ? Number(accountText) : null;

  return {
    view: isView(path) ? path : DEFAULT_VIEW,
    symbol: params.get("symbol") || null,
    accountId,
  };
}

/** 把界面状态写成 hash。
 *
 * 只写有值的参数——`#/paper?account=&symbol=` 这种空壳参数除了让链接变丑
 * 之外没有任何作用,而链接是要被人复制粘贴的。
 *
 * `URLSearchParams` 会把 `BTC/USDT:USDT` 里的 `/` 和 `:` 编码掉,解析时
 * 自动还原——合约名里带这两个字符是常态,不是边缘情况。
 */
export function formatRoute(route: Route): string {
  const params = new URLSearchParams();
  if (route.symbol) params.set("symbol", route.symbol);
  if (route.accountId !== null) params.set("account", String(route.accountId));
  const query = params.toString();
  return query === "" ? `#/${route.view}` : `#/${route.view}?${query}`;
}

export interface SymbolKey {
  exchange: string;
  symbol: string;
}

/** `gateio:BTC/USDT:USDT` → `{exchange: "gateio", symbol: "BTC/USDT:USDT"}`。
 *
 * **只在第一个冒号处切。** 合约名本身就带冒号(永续合约的结算币后缀),
 * 按冒号 split 再取 `[1]` 会把 `BTC/USDT:USDT` 截成 `BTC/USDT`——那是另一个
 * 完全合法但不存在的合约名,查出来是空数据而不是报错。
 */
export function parseSymbolKey(key: string): SymbolKey | null {
  const at = key.indexOf(":");
  if (at <= 0) return null;
  const exchange = key.slice(0, at);
  const symbol = key.slice(at + 1);
  return symbol === "" ? null : { exchange, symbol };
}

export function formatSymbolKey(value: SymbolKey): string {
  return `${value.exchange}:${value.symbol}`;
}

/** 这次变化该不该在浏览器历史里留一条记录。
 *
 * **切模块留,改参数不留。** 换标签页是一次"我去了别的地方",后退键应当
 * 回得来;而在行情列表里点过十几个合约之后,后退键要按十几下才能离开这一页
 * ——那时后退键就废了,而它恰恰是浏览器里最常用的一个键。
 */
export function shouldPushHistory(previous: Route, next: Route): boolean {
  return previous.view !== next.view;
}
