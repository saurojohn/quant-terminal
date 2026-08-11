// 标的池管理(Task 26 API / Task 30a UI)相关类型。字段名与后端 Pydantic
// schema 保持一致的 snake_case,与 market/paper/backtest 的 types.ts 同一约定。

export interface InstrumentRef {
  exchange: string;
  symbol: string;
}

export interface UniverseCreate {
  name: string;
  description?: string | null;
  members: InstrumentRef[];
  effective_from?: string;
}

export interface UniversePatch {
  name?: string;
  description?: string | null;
}

export interface UniverseMembershipUpdate {
  members: InstrumentRef[];
  effective_from?: string;
}

export interface UniverseOut {
  id: number;
  name: string;
  description: string | null;
  created_at: string;
}

export interface UniverseDetailOut extends UniverseOut {
  members: InstrumentRef[];
}

export interface UniverseSnapshotOut {
  effective_from: string;
  members: InstrumentRef[];
}
