import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  deleteUniverse,
  fetchUniverse,
  fetchUniverseSnapshots,
  updateUniverseMembership,
} from "../api/client";
import { MemberPicker } from "./MemberPicker";
import type { InstrumentRef } from "./types";
import "./UniverseDetail.css";

export function UniverseDetail({
  universeId,
  onDeleted,
}: {
  universeId: number;
  onDeleted?: () => void;
}) {
  const queryClient = useQueryClient();
  const [editingMembers, setEditingMembers] = useState(false);
  const [draftMembers, setDraftMembers] = useState<InstrumentRef[]>([]);
  const [showHistory, setShowHistory] = useState(false);

  const detailQuery = useQuery({
    queryKey: ["universe", universeId],
    queryFn: () => fetchUniverse(universeId),
  });

  const snapshotsQuery = useQuery({
    queryKey: ["universe-snapshots", universeId],
    queryFn: () => fetchUniverseSnapshots(universeId),
    enabled: showHistory,
  });

  const updateMembershipMutation = useMutation({
    mutationFn: (members: InstrumentRef[]) => updateUniverseMembership(universeId, { members }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["universe", universeId] });
      void queryClient.invalidateQueries({ queryKey: ["universe-snapshots", universeId] });
      setEditingMembers(false);
    },
  });

  const deleteMutation = useMutation({
    mutationFn: () => deleteUniverse(universeId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["universes"] });
      onDeleted?.();
    },
  });

  if (detailQuery.isLoading) return <p className="universe-detail-status">加载中…</p>;
  if (detailQuery.isError || !detailQuery.data) {
    return <p className="universe-detail-status universe-detail-status--error">无法加载标的池</p>;
  }

  const universe = detailQuery.data;

  return (
    <section className="universe-detail" data-testid="universe-detail">
      <div className="universe-detail-header">
        <h3>{universe.name}</h3>
        <button
          type="button"
          className="universe-detail-delete"
          onClick={() => {
            if (window.confirm(`确定删除标的池「${universe.name}」?`)) deleteMutation.mutate();
          }}
        >
          删除
        </button>
      </div>
      {universe.description && <p className="universe-detail-description">{universe.description}</p>}

      <h4>当前成分({universe.members.length})</h4>
      {!editingMembers && (
        <>
          <ul className="universe-detail-members">
            {universe.members.map((m) => (
              <li key={`${m.exchange}:${m.symbol}`}>
                {m.exchange}:{m.symbol}
              </li>
            ))}
          </ul>
          <button
            type="button"
            onClick={() => {
              setDraftMembers(universe.members);
              setEditingMembers(true);
            }}
          >
            编辑成分
          </button>
        </>
      )}

      {editingMembers && (
        <div className="universe-detail-edit-members">
          <MemberPicker selected={draftMembers} onChange={setDraftMembers} />
          <div className="universe-detail-edit-actions">
            <button
              type="button"
              disabled={draftMembers.length === 0 || updateMembershipMutation.isPending}
              onClick={() => updateMembershipMutation.mutate(draftMembers)}
            >
              {updateMembershipMutation.isPending ? "保存中…" : "保存(生成新快照)"}
            </button>
            <button type="button" onClick={() => setEditingMembers(false)}>
              取消
            </button>
          </div>
          {updateMembershipMutation.isError && (
            <p className="universe-detail-status universe-detail-status--error">
              {(updateMembershipMutation.error as Error).message}
            </p>
          )}
        </div>
      )}

      <button type="button" onClick={() => setShowHistory((v) => !v)}>
        {showHistory ? "收起历史快照" : "查看历史快照"}
      </button>
      {showHistory && (
        <div className="universe-detail-history">
          {snapshotsQuery.isLoading && <p className="universe-detail-status">加载中…</p>}
          {(snapshotsQuery.data ?? []).map((snapshot) => (
            <div key={snapshot.effective_from} className="universe-detail-snapshot">
              <strong>{new Date(snapshot.effective_from).toLocaleString()}</strong>
              <span>{snapshot.members.map((m) => `${m.exchange}:${m.symbol}`).join(", ")}</span>
            </div>
          ))}
        </div>
      )}

      {deleteMutation.isError && (
        <p className="universe-detail-status universe-detail-status--error">
          {(deleteMutation.error as Error).message}
        </p>
      )}
    </section>
  );
}
