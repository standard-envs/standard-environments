"use client";

import { Plus, Trash2 } from "lucide-react";
import { useState } from "react";

import { Chip } from "@/components/ui/chip";
import { Failure } from "@/components/workflow-refinement";
import type { EddBoard } from "@/data/edd-client";

import {
  boardNodes, boardPaths, EDD_LABEL, eddErrorMessage, type EddPathRecord,
  LEGACY_PATH_CATEGORIES, newPathId, PATH_CATEGORIES, PATH_STATUSES, STARTER_PATHS, toneForStatus,
} from "./edd-types";

/** Editable list of EDD scenario paths and failure probes with explicit Save. */
export function EddPathsView({
  board, canWrite, onSave,
}: {
  board: EddBoard; canWrite: boolean; onSave: (nextBoard: EddBoard) => Promise<EddBoard>;
}) {
  const nodes = boardNodes(board);
  const serverUpdatedAt = typeof board.updated_at === "string" ? board.updated_at : "";
  const [draft, setDraft] = useState<EddPathRecord[]>(() => boardPaths(board));
  const [baseUpdatedAt, setBaseUpdatedAt] = useState(serverUpdatedAt);
  const [dirty, setDirty] = useState(false);
  const [editedIds, setEditedIds] = useState<Set<string>>(() => new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [savedNotice, setSavedNotice] = useState(false);

  if (!dirty && serverUpdatedAt !== baseUpdatedAt) {
    setDraft(boardPaths(board));
    setBaseUpdatedAt(serverUpdatedAt);
    setEditedIds(new Set());
  }
  const staleServer = dirty && serverUpdatedAt !== baseUpdatedAt;

  /** Append a new path from a starter template. */
  function addPath(tpl: (typeof STARTER_PATHS)[number]) {
    setDraft((cur) => [
      ...cur,
      { id: newPathId(), name: tpl.name, category: tpl.category, trigger: tpl.trigger, expected_behavior: tpl.expected_behavior, failure_probes: tpl.failure_probes, involved_node_ids: [], status: "draft", origin: "manual", user_edited: true },
    ]);
    setDirty(true);
    setSavedNotice(false);
  }

  /** Apply a partial edit to one path card. */
  function updatePath(id: string, patch: Partial<EddPathRecord>) {
    setDraft((cur) => cur.map((item) => (item.id === id ? { ...item, ...patch, user_edited: true } : item)));
    setEditedIds((cur) => { const next = new Set(cur); next.add(id); return next; });
    setDirty(true);
    setSavedNotice(false);
  }

  /** Toggle whether a board node participates in *path*. */
  function toggleNode(path: EddPathRecord, nodeId: string) {
    const next = new Set(path.involved_node_ids);
    if (next.has(nodeId)) next.delete(nodeId);
    else next.add(nodeId);
    updatePath(path.id, { involved_node_ids: [...next] });
  }

  /** Discard local edits and reload paths from the latest server snapshot. */
  function discard() {
    setDraft(boardPaths(board));
    setBaseUpdatedAt(serverUpdatedAt);
    setEditedIds(new Set());
    setDirty(false);
    setError(undefined);
    setSavedNotice(false);
  }

  /** Persist the edited paths array on the board. */
  async function save() {
    if (!canWrite || busy) return;
    setBusy(true);
    setError(undefined);
    setSavedNotice(false);
    try {
      const rawPaths = Array.isArray(board.paths) ? board.paths : [];
      const byId = new Map(draft.map((item) => [item.id, item]));
      const rawIds = new Set<string>();
      const mergedPaths: unknown[] = [];
      for (const raw of rawPaths) {
        if (!raw || typeof raw !== "object" || Array.isArray(raw) || typeof (raw as Record<string, unknown>).id !== "string") {
          mergedPaths.push(raw);
          continue;
        }
        const entry = raw as Record<string, unknown>;
        const id = entry.id as string;
        rawIds.add(id);
        const edited = byId.get(id);
        if (!edited) continue;
        mergedPaths.push(editedIds.has(id) ? { ...entry, ...edited } : entry);
      }
      for (const item of draft) if (!rawIds.has(item.id)) mergedPaths.push(item);
      const updated = await onSave({ ...board, paths: mergedPaths });
      setDraft(boardPaths(updated));
      setBaseUpdatedAt(typeof updated.updated_at === "string" ? updated.updated_at : serverUpdatedAt);
      setEditedIds(new Set());
      setDirty(false);
      setSavedNotice(true);
    } catch (err) {
      setError(eddErrorMessage(err, "Could not save paths."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid min-w-0 gap-3">
      <div className="surface-card grid min-w-0 gap-3 p-4">
        <div className="flex min-w-0 flex-wrap items-start justify-between gap-3">
          <div className="grid min-w-0 gap-1">
            <h2 className="text-[14px] font-semibold text-text">Eval Paths, Triggers &amp; Failure Probes</h2>
            <p className="text-[12.5px] text-muted">Define each scenario path and the failure probes to exercise before graduating to an eval.</p>
          </div>
          {canWrite ? (
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              {dirty ? <button type="button" className="button-secondary" disabled={busy} onClick={discard}>Discard</button> : null}
              <button type="button" className="button-primary" disabled={busy || !dirty} onClick={() => void save()}>{busy ? "Saving…" : "Save paths"}</button>
            </div>
          ) : null}
        </div>
        {canWrite ? (
          <div className="flex min-w-0 flex-wrap gap-1.5" role="group" aria-label="Starter path templates">
            {STARTER_PATHS.map((tpl) => (
              <button key={tpl.label} type="button" className="button-secondary gap-1.5" disabled={busy} onClick={() => addPath(tpl)}>
                <Plus className="size-3.5" aria-hidden="true" />{tpl.label}
              </button>
            ))}
          </div>
        ) : null}
        {staleServer ? <p role="status" className="font-mono text-[11px] text-warn">This board changed elsewhere while you were editing. Discard to reload the latest paths, or save to overwrite them.</p> : null}
        {error ? <Failure text={error} /> : null}
        {savedNotice && !dirty ? <p role="status" className="font-mono text-[11px] text-ok">Paths saved.</p> : null}
      </div>

      {draft.length === 0 ? (
        <div className="surface-card p-6 text-center text-[12.5px] text-muted">No eval paths defined yet.</div>
      ) : (
        draft.map((path) => {
          const legacyLabel = LEGACY_PATH_CATEGORIES[path.category];
          return (
            // eslint-disable-next-line tiles/tile-card -- Full-width editable scenario path form row.
            <article key={path.id} className="surface-card grid min-w-0 gap-3 p-4">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <input aria-label="Path name" className="input min-w-[160px] flex-1 text-[13px] font-semibold" value={path.name} disabled={!canWrite || busy} onChange={(e) => updatePath(path.id, { name: e.target.value })} />
                <select aria-label={`Category for ${path.name || path.id}`} className="input text-[12px]" value={path.category} disabled={!canWrite || busy} onChange={(e) => updatePath(path.id, { category: e.target.value })}>
                  {PATH_CATEGORIES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                  {legacyLabel ? <option value={path.category}>{legacyLabel}</option> : null}
                </select>
                <select aria-label={`Status for ${path.name || path.id}`} className="input text-[12px]" value={path.status} disabled={!canWrite || busy} onChange={(e) => updatePath(path.id, { status: e.target.value })}>
                  {PATH_STATUSES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                </select>
                <Chip tone={toneForStatus(path.status)}>{path.status}</Chip>
                {canWrite ? (
                  <button type="button" aria-label={`Delete path ${path.name || path.id}`} className="button-secondary text-err" disabled={busy} onClick={() => { setDraft((cur) => cur.filter((item) => item.id !== path.id)); setDirty(true); setSavedNotice(false); }}>
                    <Trash2 className="size-3.5" aria-hidden="true" />
                  </button>
                ) : null}
              </div>
              <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-3">
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Trigger / Input</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={path.trigger} disabled={!canWrite || busy} placeholder="What kicks this eval scenario off?" onChange={(e) => updatePath(path.id, { trigger: e.target.value })} /></label>
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Expected Behavior</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={path.expected_behavior} disabled={!canWrite || busy} placeholder="Expected agent behavior and verifier outcome" onChange={(e) => updatePath(path.id, { expected_behavior: e.target.value })} /></label>
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Failure Probes</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={path.failure_probes} disabled={!canWrite || busy} placeholder="Duplicate events, rate limits, partial writes" onChange={(e) => updatePath(path.id, { failure_probes: e.target.value })} /></label>
              </div>
              {nodes.length > 0 ? (
                <div className="grid min-w-0 gap-1.5">
                  <span className={EDD_LABEL}>Involved Components</span>
                  <div className="flex min-w-0 flex-wrap gap-1.5">
                    {nodes.map((node) => {
                      const active = path.involved_node_ids.includes(node.id);
                      return (
                        <button key={node.id} type="button" aria-pressed={active} disabled={!canWrite || busy} onClick={() => toggleNode(path, node.id)} className={active ? "rounded-full border border-accent bg-accent-dim px-2.5 py-0.5 text-[11.5px] font-medium text-accent" : "rounded-full border border-border bg-elev px-2.5 py-0.5 text-[11.5px] font-medium text-muted hover:border-accent/50 hover:text-text"}>
                          {node.label}
                        </button>
                      );
                    })}
                  </div>
                </div>
              ) : null}
            </article>
          );
        })
      )}
    </div>
  );
}
