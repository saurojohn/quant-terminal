import { useQuery } from "@tanstack/react-query";
import { fetchUniverses } from "../api/client";
import "./UniverseList.css";

export function UniverseList({
  selectedId,
  onSelect,
}: {
  selectedId: number | null;
  onSelect: (universeId: number) => void;
}) {
  const universesQuery = useQuery({ queryKey: ["universes"], queryFn: fetchUniverses });
  const universes = universesQuery.data ?? [];

  return (
    <section className="universe-list" data-testid="universe-list">
      <h3>标的池</h3>
      {universesQuery.isLoading && <p className="universe-list-status">加载中…</p>}
      {universes.length === 0 && !universesQuery.isLoading && (
        <p className="universe-list-status">还没有标的池</p>
      )}
      <ul>
        {universes.map((universe) => (
          <li key={universe.id}>
            <button
              type="button"
              className={universe.id === selectedId ? "universe-list-item--active" : undefined}
              onClick={() => onSelect(universe.id)}
            >
              {universe.name}
              {universe.description && (
                <span className="universe-list-item-description">{universe.description}</span>
              )}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
