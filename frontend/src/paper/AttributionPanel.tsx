import { useQuery } from "@tanstack/react-query";
import { useRefetchOnBecomingVisible, useVisiblePolling } from "../shell/usePanelVisibility";
import { fetchAttribution } from "../api/client";
import { money } from "./format";
import type { AttributionOut } from "./types";
import "./AttributionPanel.css";

/** 盈亏归因:这段时间的钱是怎么赚到/亏掉的。
 *
 * **回测早就能回答这个问题,真金白银的账户此前不能。** 账户一个月回撤 3%,
 * 页面上只有一个"权益 98,432",查不出这 3% 是长期净多头被资金费慢性放血、
 * 每小时调仓一次的手续费磨损、还是模型真的看错了方向——而三者的处理完全
 * 相反(拉长持仓周期 / 少动手 / 重训模型)。
 *
 * 符号约定与回测报告一致,所以这份分解可以直接跟当初那份回测报告并排比较。
 */
const COST_LABEL: Record<string, string> = {
  price_pnl: "价格盈亏",
  fees: "手续费",
  funding: "资金费",
  liquidation: "强平损失",
};

/* 接在 COST_LABEL 后面读,所以这里不再重复那三个字。 */
const DOMINANT_ADVICE: Record<string, string> = {
  price_pnl: "是主要拖累——模型的方向判断出了问题,先看 walk-forward 各折是否还站得住,而不是急着调参数。",
  fees: "是主要拖累——考虑调大 min_weight_change 少动手,或拉长调仓间隔。",
  funding: "是主要拖累——净多头在正费率下会被慢性放血,考虑拉长持仓周期或对冲方向敞口。",
  liquidation: "是主要拖累——账户被强平过。这不是调参数能解决的问题:先看杠杆上限与保证金缓冲,再看那一刻的仓位是怎么建起来的。",
};

function signed(value: string): string {
  const n = Number(value);
  return `${n > 0 ? "+" : ""}${money(value)}`;
}

function cls(value: string): string | undefined {
  const n = Number(value);
  if (n > 0) return "attribution-up";
  if (n < 0) return "attribution-down";
  return undefined;
}

/** 手续费是按"正=成本"存的,所以配色要按取负之后的方向来。
 *
 * 不能写成 `cls(`-${fees}`)`——Gate.io 的 maker 返佣让 fees 变成负数时,
 * 那样会拼出 "--5" 并 `Number()` 成 NaN,颜色就悄悄没了。
 */
function costCls(value: string): string | undefined {
  return cls(String(-Number(value)));
}

export function AttributionPanel({ accountId }: { accountId: number }) {
  const query = useQuery({
    queryKey: ["attribution", accountId],
    queryFn: () => fetchAttribution(accountId, 30),
    ...useVisiblePolling(60_000),
  });
  useRefetchOnBecomingVisible(query.refetch);

  if (query.isLoading) return <p className="attribution-status">正在加载盈亏归因…</p>;
  if (query.isError || query.data === undefined) {
    return (
      <p className="attribution-status attribution-status--error">
        无法加载盈亏归因:{(query.error as Error).message}
      </p>
    );
  }

  const data: AttributionOut = query.data;
  // **空状态不能只看成交。** 强平不写成交行(见后端 `_check_liquidation`),
  // 于是一个被强平清仓、期间没有别的成交的账户,会被这里判成"什么都没
  // 发生"——而它刚亏掉几百块。
  if (data.by_symbol.length === 0 && Number(data.liquidation_loss) === 0) {
    return (
      <section className="attribution-panel">
        <h3>盈亏归因(近 30 天)</h3>
        <p className="attribution-status">这段时间没有成交,也没有资金费结算。</p>
      </section>
    );
  }

  return (
    <section className="attribution-panel" data-testid="attribution-panel">
      <h3>盈亏归因(近 30 天)</h3>

      <div className="attribution-totals">
        <div>
          <span>价格盈亏</span>
          <strong className={cls(data.price_pnl)}>{signed(data.price_pnl)}</strong>
        </div>
        {/* 手续费与资金费的符号语义不同,标签里直接写出来——否则"资金费
            -320"到底是收了还是付了,读的人得去翻文档。 */}
        <div>
          <span>手续费(正=成本)</span>
          {/* 标签已经写明"正=成本",数值就按这个约定原样显示——再翻一次
              符号会和下面的明细表对不上,读的人会以为是两个数。 */}
          <strong className={costCls(data.fees)}>{money(data.fees)}</strong>
        </div>
        <div>
          <span>资金费(正=收到)</span>
          <strong className={cls(data.funding)}>{signed(data.funding)}</strong>
        </div>
        {/* **强平损失此前完全不在这个分解里。** 后果不是"少一项"而是给出
            错误答案:实测一个被强平的账户,事件表里记着损失 598.10,而面板
            显示净额 -0.45、最大拖累"手续费"——差约 1300 倍,还把原因甩给了
            手续费。为 0 时不显示这一行,免得给没爆过仓的账户平添噪声。 */}
        {Number(data.liquidation_loss) !== 0 && (
          <div>
            <span>强平损失(正=损失)</span>
            <strong className={costCls(data.liquidation_loss)}>
              {money(data.liquidation_loss)}
            </strong>
          </div>
        )}
        <div className="attribution-net">
          <span>净额</span>
          <strong className={cls(data.net)}>{signed(data.net)}</strong>
        </div>
      </div>

      {data.dominant_cost && (
        <p className="attribution-advice" data-testid="attribution-advice">
          <strong>{COST_LABEL[data.dominant_cost]}</strong>
          {DOMINANT_ADVICE[data.dominant_cost]}
        </p>
      )}

      <div className="attribution-table-wrap">
        <table className="attribution-table">
          <thead>
            <tr>
              <th>合约</th>
              <th>价格盈亏</th>
              <th>手续费</th>
              <th>资金费</th>
              <th>净贡献</th>
              <th>成交笔数</th>
            </tr>
          </thead>
          <tbody>
            {/* 后端已按净贡献降序——读的人要找的是两头那几个,不是字母序。 */}
            {data.by_symbol.map((row) => (
              <tr key={row.symbol}>
                <td className="attribution-symbol">{row.symbol}</td>
                <td className={cls(row.price_pnl)}>{signed(row.price_pnl)}</td>
                <td className={costCls(row.fees)}>{money(row.fees)}</td>
                <td className={cls(row.funding)}>{signed(row.funding)}</td>
                <td className={cls(row.net)}>{signed(row.net)}</td>
                <td>{row.fill_count}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
