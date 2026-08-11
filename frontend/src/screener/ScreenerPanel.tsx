import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { fetchFactors, fetchUniverses, runScreener } from "../api/client";
import { ScreenerForm } from "./ScreenerForm";
import { ResultsTable } from "./ResultsTable";
import { buildScreenerRequest, emptyScreenerFormState, referencedFactorNames, validateScreenerForm } from "./screenerRequest";
import type { ScreenerResponse } from "./types";
import "./ScreenerPanel.css";

export function ScreenerPanel({
  onSelectSymbol,
}: {
  onSelectSymbol: (exchange: string, symbol: string) => void;
}) {
  const [state, setState] = useState(emptyScreenerFormState());
  const [validationError, setValidationError] = useState<string | null>(null);
  const [result, setResult] = useState<ScreenerResponse | null>(null);

  const factorsQuery = useQuery({ queryKey: ["factors"], queryFn: fetchFactors });
  const universesQuery = useQuery({ queryKey: ["universes"], queryFn: fetchUniverses });

  const screenerMutation = useMutation({
    mutationFn: runScreener,
    onSuccess: (data) => setResult(data),
  });

  function submit() {
    const error = validateScreenerForm(state);
    setValidationError(error);
    if (error) return;
    screenerMutation.mutate(buildScreenerRequest({ ...state, page: 1 }));
    setState((s) => ({ ...s, page: 1 }));
  }

  function goToPage(page: number) {
    setState((s) => ({ ...s, page }));
    screenerMutation.mutate(buildScreenerRequest({ ...state, page }));
  }

  const factors = factorsQuery.data ?? [];
  const universes = universesQuery.data ?? [];
  const factorNames = referencedFactorNames(state);
  const totalPages = result ? Math.max(1, Math.ceil(result.total / result.page_size)) : 1;

  return (
    <div className="screener-panel">
      <ScreenerForm
        state={state}
        onChange={setState}
        factors={factors}
        universes={universes}
        onSubmit={submit}
        isSubmitting={screenerMutation.isPending}
        error={validationError}
      />

      <div className="screener-panel-results">
        {screenerMutation.isError && (
          <p className="screener-panel-error">{(screenerMutation.error as Error).message}</p>
        )}
        {result && (
          <>
            <p className="screener-panel-summary">
              共 {result.total} 个匹配标的,第 {result.page}/{totalPages} 页
            </p>
            <ResultsTable factorNames={factorNames} items={result.results} onSelect={onSelectSymbol} />
            {totalPages > 1 && (
              <div className="screener-panel-pagination">
                <button type="button" disabled={result.page <= 1} onClick={() => goToPage(result.page - 1)}>
                  上一页
                </button>
                <button type="button" disabled={result.page >= totalPages} onClick={() => goToPage(result.page + 1)}>
                  下一页
                </button>
              </div>
            )}
          </>
        )}
        {!result && !screenerMutation.isPending && (
          <p className="screener-panel-status">配置条件后点击"开始筛选"</p>
        )}
      </div>
    </div>
  );
}
