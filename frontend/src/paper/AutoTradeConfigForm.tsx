import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  deleteAutoTradeConfig,
  fetchAutoTradeConfig,
  fetchAutoTradeRuns,
  fetchMLModels,
  fetchUniverses,
  resetAutoTradeKillSwitch,
  upsertAutoTradeConfig,
} from "../api/client";
import {
  buildAutoTradeConfigIn,
  emptyAutoTradeFormState,
  stateFromConfig,
  validateAutoTradeForm,
  type AutoTradeFormState,
} from "./autoTradeFormState";
import { formatScoreSummary, predictsLossOnEverything } from "./scoreSummary";
import { ThresholdPreview } from "./ThresholdPreview";
import "./AutoTradeConfigForm.css";

const INTERVALS = ["15m", "30m", "1h", "4h", "8h", "1d"] as const;

function fmtPct(value: string): string {
  const n = Number(value);
  return Number.isFinite(n) ? `${(n * 100).toFixed(2)}%` : value;
}

export function AutoTradeConfigForm({
  accountId,
  isLive = false,
}: {
  accountId: number;
  /** 实盘账户(实盘 Phase 4)——多一条 `max_notional_per_tick` 必填校验,
   * 警示文案换成更醒目的"真实资金"版本。 */
  isLive?: boolean;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<AutoTradeFormState>(emptyAutoTradeFormState());
  const [touched, setTouched] = useState(false);

  const configQuery = useQuery({
    queryKey: ["auto-trade-config", accountId],
    queryFn: () => fetchAutoTradeConfig(accountId),
    retry: false,
  });
  const runsQuery = useQuery({
    queryKey: ["auto-trade-runs", accountId],
    queryFn: () => fetchAutoTradeRuns(accountId),
    enabled: configQuery.isSuccess,
  });
  const modelsQuery = useQuery({ queryKey: ["ml-models"], queryFn: fetchMLModels });
  const universesQuery = useQuery({ queryKey: ["universes"], queryFn: fetchUniverses });

  // 配置一到达就把表单初始化成它的值——用户还没自己改过之前,表单该
  // 反映"当前生效的配置",不是一份空白草稿。之后不再跟着 `configQuery`
  // 的重新请求覆盖(`touched`),否则用户改到一半会被轮询/refetch 冲掉。
  useEffect(() => {
    if (configQuery.data && !touched) {
      setForm(stateFromConfig(configQuery.data));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在配置首次到达时同步一次
  }, [configQuery.data]);

  const upsertMutation = useMutation({
    mutationFn: () => upsertAutoTradeConfig(accountId, buildAutoTradeConfigIn(form)),
    onSuccess: () => {
      setTouched(false);
      void queryClient.invalidateQueries({ queryKey: ["auto-trade-config", accountId] });
    },
  });

  const deleteMutation = useMutation({
    mutationFn: () => deleteAutoTradeConfig(accountId),
    onSuccess: () => {
      setForm(emptyAutoTradeFormState());
      setTouched(false);
      void queryClient.invalidateQueries({ queryKey: ["auto-trade-config", accountId] });
    },
  });

  const resetKillSwitchMutation = useMutation({
    mutationFn: () => resetAutoTradeKillSwitch(accountId),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["auto-trade-config", accountId] }),
  });

  if (modelsQuery.isLoading || universesQuery.isLoading || configQuery.isLoading) {
    return <p className="auto-trade-form-status">正在加载自动调仓配置…</p>;
  }
  if (modelsQuery.isError || universesQuery.isError) {
    return <p className="auto-trade-form-status auto-trade-form-status--error">无法加载模型或标的池列表</p>;
  }

  const completedModels = (modelsQuery.data ?? []).filter((m) => m.status === "completed");
  const universes = universesQuery.data ?? [];
  const config = configQuery.data;

  const errors = validateAutoTradeForm(form, { isLive });
  const isValid = Object.keys(errors).length === 0;

  function update(patch: Partial<AutoTradeFormState>): void {
    setTouched(true);
    setForm((f) => ({ ...f, ...patch }));
  }

  return (
    <section className="auto-trade-form">
      <h3>自动调仓</h3>
      {isLive ? (
        <p className="auto-trade-form-warning auto-trade-form-warning--live">
          🔴 这是实盘账户——开启后,系统会按 cron 周期(最快每 5 分钟检测一次)自主用所选模型的实时打分
          用真实资金下单,不是模拟盘的纸面成交。交易所连接异常(WebSocket/对账健康检查失败,或超过 5
          分钟没有确认过连接健康)会自动熔断停止下单;每次调仓的**下单成交额**超过下面的安全阀上限也会
          整单拒绝。开启前请确认已经成功测试过一次交易所连接。
        </p>
      ) : (
        <p className="auto-trade-form-warning">
          ⚠️ 开启后,系统会按 cron 周期(最快每 5 分钟检测一次)自主用所选模型的实时打分给这个账户下单——
          即便是模拟盘,也是系统自己决定下单,不是你手动点的。请先确认策略与安全阀参数。
        </p>
      )}

      {config?.kill_switch_tripped && (
        <div className="auto-trade-form-kill-switch" data-testid="kill-switch-banner">
          <p>
            🛑 已触发熔断,自动调仓已停止执行。原因:
            <span className="auto-trade-form-kill-switch-reason">{config.kill_switch_reason}</span>
          </p>
          <button
            type="button"
            onClick={() => resetKillSwitchMutation.mutate()}
            disabled={resetKillSwitchMutation.isPending}
          >
            {resetKillSwitchMutation.isPending ? "复位中…" : "确认已处理,复位熔断"}
          </button>
        </div>
      )}

      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (isValid) upsertMutation.mutate();
        }}
      >
        <div className="auto-trade-form-row">
          <label htmlFor="atf-enabled">
            <input
              id="atf-enabled"
              type="checkbox"
              checked={form.enabled}
              onChange={(e) => update({ enabled: e.target.checked })}
            />
            启用自动调仓
          </label>
        </div>

        <div className="auto-trade-form-row">
          <label htmlFor="atf-model">驱动模型</label>
          <select
            id="atf-model"
            value={form.modelId ?? ""}
            onChange={(e) => update({ modelId: e.target.value === "" ? null : Number(e.target.value) })}
          >
            <option value="">选择模型…</option>
            {completedModels.map((m) => (
              <option key={m.id} value={m.id}>
                #{m.id} · {m.name}
              </option>
            ))}
          </select>
          {errors.modelId && <span className="auto-trade-form-error">{errors.modelId}</span>}
          {completedModels.length === 0 && (
            <span className="auto-trade-form-hint">还没有训练完成的模型——先去"模型"页训练一个</span>
          )}
        </div>

        <div className="auto-trade-form-row">
          <label htmlFor="atf-universe">标的池</label>
          <select
            id="atf-universe"
            value={form.universeId ?? ""}
            onChange={(e) => update({ universeId: e.target.value === "" ? null : Number(e.target.value) })}
          >
            <option value="">选择标的池…</option>
            {universes.map((u) => (
              <option key={u.id} value={u.id}>
                {u.name}
              </option>
            ))}
          </select>
          {errors.universeId && <span className="auto-trade-form-error">{errors.universeId}</span>}
        </div>

        <div className="auto-trade-form-row">
          <label htmlFor="atf-interval">K 线周期</label>
          <select id="atf-interval" value={form.interval} onChange={(e) => update({ interval: e.target.value })}>
            {INTERVALS.map((iv) => (
              <option key={iv} value={iv}>
                {iv}
              </option>
            ))}
          </select>
        </div>

        <div className="auto-trade-form-row">
          <label htmlFor="atf-top-n">Top N(做多标的数)</label>
          <input
            id="atf-top-n"
            type="number"
            min="1"
            value={form.topN}
            onChange={(e) => update({ topN: Number(e.target.value) })}
          />
          {errors.topN && <span className="auto-trade-form-error">{errors.topN}</span>}
        </div>

        <div className="auto-trade-form-row">
          <label htmlFor="atf-allow-short">
            <input
              id="atf-allow-short"
              type="checkbox"
              checked={form.allowShort}
              onChange={(e) => update({ allowShort: e.target.checked })}
            />
            允许做空(打分最低的 top N 个)
          </label>
        </div>

        <fieldset className="auto-trade-form-safety">
          <legend>安全阀</legend>

          <div className="auto-trade-form-row">
            <label htmlFor="atf-leverage-cap">组合杠杆上限</label>
            <input
              id="atf-leverage-cap"
              type="text"
              inputMode="decimal"
              value={form.leverageCap}
              onChange={(e) => update({ leverageCap: e.target.value })}
            />
            {errors.leverageCap && <span className="auto-trade-form-error">{errors.leverageCap}</span>}
          </div>

          <div className="auto-trade-form-row">
            <label htmlFor="atf-min-interval">最小调仓间隔(分钟)</label>
            <input
              id="atf-min-interval"
              type="number"
              min="1"
              value={form.minRebalanceIntervalMinutes}
              onChange={(e) => update({ minRebalanceIntervalMinutes: Number(e.target.value) })}
            />
            {errors.minRebalanceIntervalMinutes && (
              <span className="auto-trade-form-error">{errors.minRebalanceIntervalMinutes}</span>
            )}
          </div>

          <div className="auto-trade-form-row">
            <label htmlFor="atf-margin-buffer">保证金缓冲</label>
            <input
              id="atf-margin-buffer"
              type="text"
              inputMode="decimal"
              value={form.marginBuffer}
              onChange={(e) => update({ marginBuffer: e.target.value })}
            />
            {errors.marginBuffer && <span className="auto-trade-form-error">{errors.marginBuffer}</span>}
          </div>

          <div className="auto-trade-form-row">
            <label htmlFor="atf-min-weight-change">最小权重变动阈值</label>
            <input
              id="atf-min-weight-change"
              type="text"
              inputMode="decimal"
              value={form.minWeightChange}
              onChange={(e) => update({ minWeightChange: e.target.value })}
            />
            {errors.minWeightChange && <span className="auto-trade-form-error">{errors.minWeightChange}</span>}
          </div>

          <div className="auto-trade-form-row">
            <label htmlFor="atf-min-score">最低分门槛(留空 = 不设)</label>
            <input
              id="atf-min-score"
              type="text"
              inputMode="decimal"
              placeholder="留空"
              value={form.minScore}
              onChange={(e) => update({ minScore: e.target.value })}
            />
            {/* 这句话是这个字段存在的理由,不是可有可无的说明文字:排名永远
                会挑满一个组合,所以"没有门槛"意味着策略在模型看空全池时照样
                满仓。上面调仓记录里的「全池最高分为负」角标就是这种情况。 */}
            <span className="auto-trade-form-hint">
              排名永远会挑满一个组合,哪怕模型对全池都是负预测。设了门槛之后,
              分数不够的名额留成现金(不会摊给够格的那几个)。做空对称:要求
              分数低于门槛的相反数。打分实测在 1e-3 量级。
            </span>
            {errors.minScore && <span className="auto-trade-form-error">{errors.minScore}</span>}
            <ThresholdPreview accountId={accountId} />
          </div>

          <div className="auto-trade-form-row">
            <label htmlFor="atf-maker-offset">挂单调仓偏移(基点,留空 = 市价单)</label>
            <input
              id="atf-maker-offset"
              type="text"
              inputMode="decimal"
              placeholder="留空"
              value={form.makerOffsetBps}
              onChange={(e) => update({ makerOffsetBps: e.target.value })}
            />
            <span className="auto-trade-form-hint">
              调仓改为挂 post-only 限价单,挂在标记价 ± 该基点数处。省下的是
              taker 与 maker 的费差(maker 常常是<strong>返佣</strong>),
              代价是<strong>可能不成交</strong>——这一轮就没调到目标权重,
              下一轮从实际持仓重新算。每轮开始会先撤掉上一轮自己挂的单
              (不碰你手工挂的单)。
            </span>
            {errors.makerOffsetBps && (
              <span className="auto-trade-form-error">{errors.makerOffsetBps}</span>
            )}
          </div>

          {isLive && (
            <div className="auto-trade-form-row">
              <label htmlFor="atf-max-notional">单次调仓下单成交额上限(实盘必填)</label>
              <input
                id="atf-max-notional"
                type="text"
                inputMode="decimal"
                value={form.maxNotionalPerTick}
                onChange={(e) => update({ maxNotionalPerTick: e.target.value })}
              />
              {errors.maxNotionalPerTick && (
                <span className="auto-trade-form-error">{errors.maxNotionalPerTick}</span>
              )}
              <span className="auto-trade-form-hint">
                一次 tick 里**所有订单**的名义价值合计(平仓单 + 建仓单都算)超过这个
                数字就整单拒绝,不做部分执行。注意它不是"目标持仓有多大"——一轮完整
                换仓要先平旧仓再建新仓,成交额约为目标仓位的两倍,按目标仓位的量级
                配这个数字会在第一次换仓时就被拒。
              </span>
            </div>
          )}

          {/* **不放在 isLive 里。** 这个闸约束的是"下单相对市场深度",
              模拟盘上开着同样有意义——能在动真钱之前就看出策略会在哪些
              标的上撞墙。 */}
          <div className="auto-trade-form-row">
            <label htmlFor="atf-max-participation">单标的流动性上限(可选)</label>
            <input
              id="atf-max-participation"
              type="text"
              inputMode="decimal"
              placeholder="比例,如 0.1 = 一根 bar 成交额的 10%;留空 = 不限制"
              value={form.maxBarParticipation}
              onChange={(e) => update({ maxBarParticipation: e.target.value })}
            />
            {errors.maxBarParticipation && (
              <span className="auto-trade-form-error">{errors.maxBarParticipation}</span>
            )}
            <span className="auto-trade-form-hint">
              单个标的的**加仓**最多占该标的近 20 根 bar 成交额中位数的这个比例,
              超过就跳过这一条腿(其余标的照常调仓),原因记进调仓流水。
              <strong>减仓与平仓永远放行</strong>——把人锁在一个已经过大的仓位里更危险。
              上面那个名义上限管的是"一轮动多少钱",这个管的是"这个市场吃不吃得下"。
            </span>
          </div>

          {isLive && (
            <div className="auto-trade-form-row">
              <label htmlFor="atf-max-drawdown">回撤上限(实盘必填)</label>
              <input
                id="atf-max-drawdown"
                type="text"
                inputMode="decimal"
                placeholder="如 0.15 = 回撤 15% 熔断"
                value={form.maxDrawdownPct}
                onChange={(e) => update({ maxDrawdownPct: e.target.value })}
              />
              {errors.maxDrawdownPct && (
                <span className="auto-trade-form-error">{errors.maxDrawdownPct}</span>
              )}
              <span className="auto-trade-form-hint">
                权益自<strong>历史高点</strong>跌超这个比例就熔断。上面几条约束的都是
                「单次调仓能做多大动作」,这一条是唯一会因为「在亏钱」而停手的。
              </span>
            </div>
          )}

          {isLive && (
            <div className="auto-trade-form-row">
              <label htmlFor="atf-max-daily-loss">日亏上限(实盘必填)</label>
              <input
                id="atf-max-daily-loss"
                type="text"
                inputMode="decimal"
                placeholder="如 0.10 = 一天跌 10% 熔断"
                value={form.maxDailyLossPct}
                onChange={(e) => update({ maxDailyLossPct: e.target.value })}
              />
              {errors.maxDailyLossPct && (
                <span className="auto-trade-form-error">{errors.maxDailyLossPct}</span>
              )}
              <span className="auto-trade-form-hint">
                <strong>滚动 24 小时</strong>(不是自然日)内跌超这个比例就熔断。
                与回撤上限互补:回撤抓慢性失血,日亏抓急性事故。
              </span>
            </div>
          )}
        </fieldset>

        <div className="auto-trade-form-actions">
          <button type="submit" disabled={!isValid || upsertMutation.isPending}>
            {upsertMutation.isPending ? "保存中…" : config ? "更新配置" : "创建配置"}
          </button>
          {config && (
            <button
              type="button"
              className="auto-trade-form-delete"
              onClick={() => deleteMutation.mutate()}
              disabled={deleteMutation.isPending}
            >
              {deleteMutation.isPending ? "删除中…" : "删除配置"}
            </button>
          )}
        </div>

        {upsertMutation.isError && (
          <p className="auto-trade-form-status auto-trade-form-status--error">
            保存失败:{(upsertMutation.error as Error).message}
          </p>
        )}
      </form>

      {config && (
        <div className="auto-trade-form-meta">
          <span>上次调仓:{config.last_run_at ? new Date(config.last_run_at).toLocaleString() : "从未运行"}</span>
        </div>
      )}

      {runsQuery.data && runsQuery.data.length > 0 && (
        <div className="auto-trade-form-runs">
          <h4>最近调仓记录</h4>
          <table>
            <thead>
              <tr>
                <th>时间</th>
                <th>目标权重</th>
                <th>实际权重</th>
                <th>打分</th>
                <th>缩减比例</th>
                <th>订单数</th>
                <th>备注</th>
              </tr>
            </thead>
            <tbody>
              {runsQuery.data.map((run) => (
                <tr key={run.id} className={run.error ? "auto-trade-form-run-row--error" : undefined}>
                  <td>{new Date(run.ts).toLocaleString()}</td>
                  <td>
                    {Object.entries(run.target_weights)
                      .map(([symbol, weight]) => `${symbol}: ${fmtPct(weight)}`)
                      .join(", ") || "—"}
                  </td>
                  <td>
                    {Object.entries(run.achieved_weights)
                      .map(([symbol, weight]) => `${symbol}: ${fmtPct(weight)}`)
                      .join(", ") || "—"}
                  </td>
                  <td>
                    {/* 用 falsy 判断而不是 `=== null`:字段**缺失**(比如前端
                        比后端新、或滚动发布期间打到了旧实例)会是 undefined,
                        严格判 null 会让它漏进下面的格式化函数,整页白屏。
                        一个多出来的字段不该有这种杀伤力。 */}
                    {!run.score_summary ? (
                      // 这一轮没走到打分那一步,与"打了分但都是 0"是两回事。
                      "—"
                    ) : (
                      <>
                        {formatScoreSummary(run.score_summary)}
                        {predictsLossOnEverything(run.score_summary, configQuery.data?.allow_short ?? false) && (
                          <span
                            className="auto-trade-form-run-warning"
                            title="模型对全池所有标的的预测都是负收益,但 top-N 排名仍然排出了一个满仓组合。要避免这种「没有机会也满仓换手」的情况,需要一条最低分门槛。"
                          >
                            全池最高分为负
                          </span>
                        )}
                      </>
                    )}
                  </td>
                  <td>{run.scaled_down ? fmtPct(run.scaled_down) : "—"}</td>
                  <td>{run.order_count}</td>
                  <td>{run.error ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
