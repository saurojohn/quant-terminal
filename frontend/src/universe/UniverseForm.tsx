import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { createUniverse } from "../api/client";
import { MemberPicker } from "./MemberPicker";
import {
  buildUniverseRequest,
  emptyUniverseFormState,
  validateUniverseForm,
  type UniverseFormState,
} from "./universeFormValidation";
import "./UniverseForm.css";

export function UniverseForm({ onCreated }: { onCreated?: (universeId: number) => void }) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<UniverseFormState>(emptyUniverseFormState());

  const errors = validateUniverseForm(form);
  const isValid = Object.keys(errors).length === 0;

  const createMutation = useMutation({
    mutationFn: () => createUniverse(buildUniverseRequest(form)),
    onSuccess: (universe) => {
      void queryClient.invalidateQueries({ queryKey: ["universes"] });
      setForm(emptyUniverseFormState());
      onCreated?.(universe.id);
    },
  });

  return (
    <form
      className="universe-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (isValid) createMutation.mutate();
      }}
    >
      <h3>新建标的池</h3>

      <div className="universe-form-row">
        <label htmlFor="uf-name">名称</label>
        <input
          id="uf-name"
          type="text"
          value={form.name}
          onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
        />
        {errors.name && <span className="universe-form-error">{errors.name}</span>}
      </div>

      <div className="universe-form-row">
        <label htmlFor="uf-description">描述(可选)</label>
        <input
          id="uf-description"
          type="text"
          value={form.description}
          onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
        />
      </div>

      <div className="universe-form-row">
        <label>成分合约</label>
        <MemberPicker
          selected={form.members}
          onChange={(members) => setForm((f) => ({ ...f, members }))}
        />
        {errors.members && <span className="universe-form-error">{errors.members}</span>}
      </div>

      <button type="submit" disabled={!isValid || createMutation.isPending}>
        {createMutation.isPending ? "创建中…" : "创建标的池"}
      </button>

      {createMutation.isError && (
        <p className="universe-form-status universe-form-status--error">
          {(createMutation.error as Error).message}
        </p>
      )}
    </form>
  );
}
