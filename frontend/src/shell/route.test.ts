import { describe, expect, it } from "vitest";
import {
  DEFAULT_VIEW,
  formatRoute,
  formatSymbolKey,
  parseRoute,
  parseSymbolKey,
  shouldPushHistory,
  type Route,
} from "./route";

function route(overrides: Partial<Route> = {}): Route {
  return { view: "market", symbol: null, accountId: null, ...overrides };
}

describe("parseRoute", () => {
  it("空 hash 落到默认视图——首次打开应用就是这种情况", () => {
    expect(parseRoute("")).toEqual(route({ view: DEFAULT_VIEW }));
  });

  it("认得出各个模块", () => {
    expect(parseRoute("#/paper").view).toBe("paper");
    expect(parseRoute("#/backtest").view).toBe("backtest");
  });

  it("认不出的路径回落到默认视图,不抛异常", () => {
    // URL 是用户可以随手编辑的输入,手抖删掉一个字母不该换来白屏。
    expect(parseRoute("#/papr").view).toBe(DEFAULT_VIEW);
    expect(parseRoute("#/../../etc/passwd").view).toBe(DEFAULT_VIEW);
  });

  it("少了斜杠也认", () => {
    expect(parseRoute("#paper").view).toBe("paper");
  });

  it("还原合约名里的斜杠和冒号", () => {
    // `BTC/USDT:USDT` 里这两个字符是常态,不是边缘情况。
    const parsed = parseRoute("#/market?symbol=gateio%3ABTC%2FUSDT%3AUSDT");
    expect(parsed.symbol).toBe("gateio:BTC/USDT:USDT");
  });

  it("账户 id 解析成数字", () => {
    expect(parseRoute("#/paper?account=51").accountId).toBe(51);
  });

  it("不是纯数字的账户 id 当作没给,而不是 NaN", () => {
    // `Number("")` 是 0,`Number("abc")` 是 NaN——0 会去查一个不存在的账户,
    // NaN 会拼出 `/accounts/NaN` 这种请求。两者都得挡在这里。
    expect(parseRoute("#/paper?account=abc").accountId).toBeNull();
    expect(parseRoute("#/paper?account=").accountId).toBeNull();
    expect(parseRoute("#/paper?account=5.5").accountId).toBeNull();
    expect(parseRoute("#/paper?account=-1").accountId).toBeNull();
  });

  it("多个参数一起解析", () => {
    const parsed = parseRoute("#/paper?account=51&symbol=gateio%3AETH%2FUSDT%3AUSDT");
    expect(parsed).toEqual({
      view: "paper",
      accountId: 51,
      symbol: "gateio:ETH/USDT:USDT",
    });
  });
});

describe("formatRoute", () => {
  it("没有参数时只写路径,不留空壳参数", () => {
    // `#/paper?account=&symbol=` 除了让链接变丑没有任何作用,而链接是要被
    // 人复制粘贴的。
    expect(formatRoute(route({ view: "paper" }))).toBe("#/paper");
  });

  it("只写有值的那些", () => {
    expect(formatRoute(route({ view: "paper", accountId: 51 }))).toBe("#/paper?account=51");
  });

  it("编码合约名里的特殊字符", () => {
    const formatted = formatRoute(route({ symbol: "gateio:BTC/USDT:USDT" }));
    expect(formatted).not.toContain("gateio:BTC/USDT");
    expect(parseRoute(formatted).symbol).toBe("gateio:BTC/USDT:USDT");
  });

  it("和 parseRoute 往返一致", () => {
    const original = route({ view: "paper", accountId: 51, symbol: "gateio:ETH/USDT:USDT" });
    expect(parseRoute(formatRoute(original))).toEqual(original);
  });
});

describe("parseSymbolKey", () => {
  it("只在第一个冒号处切——合约名本身就带冒号", () => {
    // 按冒号 split 再取 [1],`BTC/USDT:USDT` 会被截成 `BTC/USDT`:那是另一个
    // 完全合法但不存在的合约名,查出来是空数据而不是报错。
    expect(parseSymbolKey("gateio:BTC/USDT:USDT")).toEqual({
      exchange: "gateio",
      symbol: "BTC/USDT:USDT",
    });
  });

  it("现货那种不带结算后缀的也认", () => {
    expect(parseSymbolKey("binance:BTC/USDT")).toEqual({
      exchange: "binance",
      symbol: "BTC/USDT",
    });
  });

  it("形状不对的返回 null,不返回半个对象", () => {
    expect(parseSymbolKey("没有冒号")).toBeNull();
    expect(parseSymbolKey(":BTC/USDT")).toBeNull();
    expect(parseSymbolKey("gateio:")).toBeNull();
    expect(parseSymbolKey("")).toBeNull();
  });

  it("和 formatSymbolKey 往返一致", () => {
    const key = { exchange: "gateio", symbol: "BTC/USDT:USDT" };
    expect(parseSymbolKey(formatSymbolKey(key))).toEqual(key);
  });
});

describe("shouldPushHistory", () => {
  it("切换模块留一条历史记录", () => {
    expect(shouldPushHistory(route({ view: "market" }), route({ view: "paper" }))).toBe(true);
  });

  it("只是换了个合约不留", () => {
    // 在行情列表里点过十几个合约之后,后退键要按十几下才能离开这一页——
    // 那时后退键就废了,而它恰恰是浏览器里最常用的一个键。
    expect(
      shouldPushHistory(
        route({ symbol: "gateio:BTC/USDT:USDT" }),
        route({ symbol: "gateio:ETH/USDT:USDT" }),
      ),
    ).toBe(false);
  });

  it("只是换了个账户也不留", () => {
    expect(
      shouldPushHistory(route({ view: "paper", accountId: 1 }), route({ view: "paper", accountId: 2 })),
    ).toBe(false);
  });
});
