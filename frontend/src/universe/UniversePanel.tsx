import { useState } from "react";
import { UniverseList } from "./UniverseList";
import { UniverseForm } from "./UniverseForm";
import { UniverseDetail } from "./UniverseDetail";
import "./UniversePanel.css";

export function UniversePanel() {
  const [selectedId, setSelectedId] = useState<number | null>(null);

  return (
    <div className="universe-panel">
      <div className="universe-panel-sidebar">
        <UniverseList selectedId={selectedId} onSelect={setSelectedId} />
        <UniverseForm onCreated={setSelectedId} />
      </div>
      <div className="universe-panel-main">
        {selectedId === null && <p className="universe-panel-status">选择一个标的池,或新建一个</p>}
        {selectedId !== null && (
          <UniverseDetail universeId={selectedId} onDeleted={() => setSelectedId(null)} />
        )}
      </div>
    </div>
  );
}
