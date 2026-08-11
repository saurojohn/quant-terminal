import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { fetchFactors, fetchUniverses, runFactorEval } from "../api/client";
import { FactorLibrary } from "./FactorLibrary";
import { FactorEvalForm } from "./FactorEvalForm";
import { ICSummaryCard } from "./ICSummaryCard";
import { LineChart } from "./LineChart";
import { icSeriesToLineChart, quantileLayersToLineChart } from "./chartData";
import { buildFactorEvalRequest, emptyFactorEvalFormState, validateFactorEvalForm } from "./factorEvalRequest";
import type { FactorEvalResponse } from "./types";
import "./FactorEvalPanel.css";

export function FactorEvalPanel() {
  const factorsQuery = useQuery({ queryKey: ["factors"], queryFn: fetchFactors });
  const universesQuery = useQuery({ queryKey: ["universes"], queryFn: fetchUniverses });

  const [state, setState] = useState(emptyFactorEvalFormState());
  const [validationError, setValidationError] = useState<string | null>(null);
  const [result, setResult] = useState<FactorEvalResponse | null>(null);

  const evalMutation = useMutation({
    mutationFn: runFactorEval,
    onSuccess: (data) => setResult(data),
  });

  function submit() {
    const error = validateFactorEvalForm(state);
    setValidationError(error);
    if (error) return;
    evalMutation.mutate(buildFactorEvalRequest(state));
  }

  const factors = factorsQuery.data ?? [];
  const universes = universesQuery.data ?? [];
  const decayEntries = result ? Object.entries(result.decay).sort((a, b) => Number(a[0]) - Number(b[0])) : [];

  return (
    <div className="factor-eval-panel">
      <div className="factor-eval-panel-sidebar">
        <section>
          <h3>因子库</h3>
          <FactorLibrary factors={factors} />
        </section>
        <section>
          <h3>因子评价</h3>
          <FactorEvalForm
            state={state}
            onChange={setState}
            factors={factors}
            universes={universes}
            onSubmit={submit}
            isSubmitting={evalMutation.isPending}
            error={validationError}
          />
        </section>
      </div>

      <div className="factor-eval-panel-main">
        {evalMutation.isError && (
          <p className="factor-eval-panel-error">{(evalMutation.error as Error).message}</p>
        )}
        {!result && !evalMutation.isPending && (
          <p className="factor-eval-panel-status">配置评价参数后点击"开始评价"</p>
        )}
        {result && (
          <>
            <h4>{result.factor_name} — IC 摘要</h4>
            <ICSummaryCard
              summary={result.ic_summary}
              isNReasonable={result.is_n_reasonable}
              recommendedNQuantiles={result.recommended_n_quantiles}
            />

            <h4>IC 时序图</h4>
            <LineChart series={icSeriesToLineChart(result.ic_series)} />

            <h4>分层回测累计收益曲线</h4>
            <LineChart series={quantileLayersToLineChart(result.quantile_layer_returns)} />

            {decayEntries.length > 0 && (
              <>
                <h4>因子衰减(持有期 → IC)</h4>
                <table className="factor-eval-decay-table">
                  <thead>
                    <tr>
                      {decayEntries.map(([h]) => (
                        <th key={h}>{h}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    <tr>
                      {decayEntries.map(([h, v]) => (
                        <td key={h}>{v.toFixed(4)}</td>
                      ))}
                    </tr>
                  </tbody>
                </table>
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
}
