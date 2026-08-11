import type { InstrumentRef, UniverseCreate } from "./types";

export interface UniverseFormState {
  name: string;
  description: string;
  members: InstrumentRef[];
}

export function emptyUniverseFormState(): UniverseFormState {
  return { name: "", description: "", members: [] };
}

export function validateUniverseForm(state: UniverseFormState): Record<string, string> {
  const errors: Record<string, string> = {};
  if (state.name.trim() === "") errors.name = "必填";
  if (state.members.length === 0) errors.members = "至少选择一个合约";
  return errors;
}

export function buildUniverseRequest(state: UniverseFormState): UniverseCreate {
  return {
    name: state.name,
    description: state.description.trim() === "" ? null : state.description,
    members: state.members,
  };
}
