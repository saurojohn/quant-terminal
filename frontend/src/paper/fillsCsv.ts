import type { FillOut } from "./types";

/** 把成交流水导成 CSV,给 Excel / 报税 / 和交易所对账单核对用。
 *
 * 页面上的成交表只是给人扫一眼的:它按 `num(qty, 4)` 截位显示,也不可能
 * 一次铺开几千行。真要拿去和交易所的账单逐笔对、或者算一年的手续费总额,
 * 需要的是一份**未经截位**的原始流水。
 *
 * 这个模块是纯函数,所以下面几件容易错、又都能悄悄出错的事可以单独测:
 *
 *  1. **数值一律按 API 给的字符串原样写出,绝不过 `Number()`**。后端用
 *     `Decimal` 存,`0.000000015` 这类数量过一遍 JS 的 float 就再也回不来了,
 *     而这份文件的用途恰恰是"精确到分"的核对。
 *  2. **带 UTF-8 BOM**。没有它,Excel 会把中文表头读成乱码——CSV 本身没有
 *     编码声明,Excel 默认按系统本地编码猜。
 *  3. **公式注入只对文本列设防,不碰数字列**。`=`/`+`/`@` 开头的单元格会被
 *     Excel 当公式执行,但"给所有以 `-` 开头的字段加引号前缀"这种一刀切写法
 *     会把 `-77.30` 变成文本 `'-77.30`,整列数字就没法求和了——而负数在这份
 *     文件里遍地都是(亏损、maker 返佣、付出的资金费)。
 */

/** 把 Python `Decimal` 的科学计数法展开成普通小数,一位数字都不丢。
 *
 * 后端的 `Decimal("0E-8")` 就这样原样序列化进 JSON,直接写进 CSV 的话
 * "已实现盈亏"这一列里会出现 `0E-8`——Excel 对它的解释在各版本/各区域设置
 * 下并不一致,而这一列是要被求和的。
 *
 * **不能用 `Number(s).toFixed()` 绕过去**:那正是这个模块开头就明令禁止的
 * 那条路,`0.000000015` 会在往返中被改写。这里只做字符串上的小数点平移。
 */
export function plainDecimal(value: string): string {
  const match = /^([+-]?)(\d+)(?:\.(\d*))?[eE]([+-]?\d+)$/.exec(value);
  if (match === null) return value;
  const [, sign, intPart, fracPart = "", expText] = match;
  const digits = intPart + fracPart;
  // 小数点当前在 intPart 之后,指数把它往右移 exp 位(负数即左移)。
  const pointAt = intPart.length + Number(expText);
  if (pointAt <= 0) return `${sign}0.${"0".repeat(-pointAt)}${digits}`;
  if (pointAt >= digits.length) return `${sign}${digits}${"0".repeat(pointAt - digits.length)}`;
  return `${sign}${digits.slice(0, pointAt)}.${digits.slice(pointAt)}`;
}

const HEADERS = [
  "时间(UTC)",
  "合约",
  "方向",
  "数量",
  "价格",
  "手续费",
  "Maker",
  "已实现盈亏",
  "订单号",
] as const;

/** RFC 4180:行分隔用 CRLF。Excel 对纯 LF 的容忍度在各版本间并不一致。 */
const EOL = "\r\n";

/** 数字列专用:展开科学计数法后再按 CSV 规则转义。 */
function numeric(field: string): string {
  return quote(plainDecimal(field));
}

function quote(field: string): string {
  if (/[",\r\n]/.test(field)) return `"${field.replace(/"/g, '""')}"`;
  return field;
}

/** 文本列专用:挡住 Excel 公式注入。
 *
 * 只用在 symbol 这种"内容来自交易所、我们不生成"的列上。数字列由我们自己
 * 按 Decimal 字符串写出,已知安全,套上去只会把负数变成文本。
 */
function text(field: string): string {
  const guarded = /^[=+\-@\t\r]/.test(field) ? `'${field}` : field;
  return quote(guarded);
}

/** 成交方向由 `qty` 的符号决定(正 = 买入/开多),和 `emergency.py` 里
 *  判断持仓方向用的是同一个约定。 */
function side(qty: string): string {
  return Number(qty) >= 0 ? "买入" : "卖出";
}

export function buildFillsCsv(fills: FillOut[]): string {
  const rows = fills.map((fill) =>
    [
      quote(fill.ts),
      text(fill.symbol),
      quote(side(fill.qty)),
      numeric(fill.qty),
      numeric(fill.price),
      numeric(fill.fee),
      quote(fill.is_maker ? "是" : "否"),
      numeric(fill.realized_pnl),
      quote(String(fill.order_id)),
    ].join(","),
  );
  // 末尾留一个 EOL:很多工具把"最后一行没有换行"当成文件被截断了。
  return `﻿${[HEADERS.join(","), ...rows].join(EOL)}${EOL}`;
}

/** 文件名带上账户和区间——从"下载"文件夹里翻出三个月前那份时,
 *  `fills.csv` 和 `fills (3).csv` 是分不出来的。 */
export function fillsCsvFilename(accountId: number, days: number, now: Date): string {
  return `fills-account${accountId}-${days}d-${now.toISOString().slice(0, 10)}.csv`;
}
