"use client";

import { Plus, Trash2 } from "lucide-react";

import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import type { EddBoard } from "@/data/edd-client";

import { EddEditorHeader, type EddSaveStatus } from "./edd-drafts";
import {
  boardNodes, boardPaths, EDD_LABEL, type EddPathRecord,
  LEGACY_PATH_CATEGORIES, newPathId, PATH_CATEGORIES, PATH_STATUSES, STARTER_PATHS, toneForStatus,
} from "./edd-types";

/** Editable scenario paths and failure probes. *board* already carries the unsaved edits. */
export function EddPathsView({
  board, canWrite, dirty, status, onEdit, onSave, onDiscard,
}: {
  board: EddBoard; canWrite: boolean; dirty: boolean; status: EddSaveStatus;
  onEdit: (id: string, patch: Partial<EddPathRecord> | null) => void; onSave: () => void; onDiscard: () => void;
}) {
  const nodes = boardNodes(board);
  const paths = boardPaths(board);
  const busy = Boolean(status.busy);

  /** Append a new path from a starter template. */
  function addPath({ name, category, trigger, expected_behavior, failure_probes }: (typeof STARTER_PATHS)[number]) {
    const id = newPathId();
    onEdit(id, { id, name, category, trigger, expected_behavior, failure_probes, involved_node_ids: [], status: "draft", origin: "manual" });
  }

  /** Toggle whether a board node participates in *path*. */
  function toggleNode(path: EddPathRecord, nodeId: string) {
    const ids = path.involved_node_ids;
    onEdit(path.id, { involved_node_ids: ids.includes(nodeId) ? ids.filter((id) => id !== nodeId) : [...ids, nodeId] });
  }

  return (
    <div className="grid min-w-0 gap-3">
      <EddEditorHeader title="Eval Paths, Triggers & Failure Probes" saveLabel="Save paths" savedText="Paths saved." canWrite={canWrite} dirty={dirty} status={status} onSave={onSave} onDiscard={onDiscard}>
        {canWrite ? (
          <div className="flex min-w-0 flex-wrap gap-1.5" role="group" aria-label="Starter path templates">
            {STARTER_PATHS.map((tpl) => (
              <button key={tpl.label} type="button" className="button-secondary gap-1.5" disabled={busy} onClick={() => addPath(tpl)}>
                <Plus className="size-3.5" aria-hidden="true" />{tpl.label}
              </button>
            ))}
          </div>
        ) : null}
      </EddEditorHeader>

      {paths.length === 0 ? (
        <div className="surface-card p-6 text-center text-[12.5px] text-muted">No eval paths defined yet.</div>
      ) : (
        <TileGrid>{paths.map((path) => {
          const legacyLabel = LEGACY_PATH_CATEGORIES[path.category];
          return (
            <Tile key={path.id} expanded className="gap-3 p-4">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <input aria-label="Path name" className="input min-w-[160px] flex-1 text-[13px] font-semibold" value={path.name} disabled={!canWrite || busy} onChange={(e) => onEdit(path.id, { name: e.target.value })} />
                <select aria-label={`Category for ${path.name || path.id}`} className="input text-[12px]" value={path.category} disabled={!canWrite || busy} onChange={(e) => onEdit(path.id, { category: e.target.value })}>
                  {PATH_CATEGORIES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                  {legacyLabel ? <option value={path.category}>{legacyLabel}</option> : null}
                </select>
                <select aria-label={`Status for ${path.name || path.id}`} className="input text-[12px]" value={path.status} disabled={!canWrite || busy} onChange={(e) => onEdit(path.id, { status: e.target.value })}>
                  {PATH_STATUSES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                </select>
                <Chip tone={toneForStatus(path.status)}>{path.status}</Chip>
                {canWrite ? (
                  <button type="button" aria-label={`Delete path ${path.name || path.id}`} className="button-secondary text-err" disabled={busy} onClick={() => onEdit(path.id, null)}>
                    <Trash2 className="size-3.5" aria-hidden="true" />
                  </button>
                ) : null}
              </div>
              <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-3">
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Trigger / Input</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={path.trigger} disabled={!canWrite || busy} placeholder="What kicks this eval scenario off?" onChange={(e) => onEdit(path.id, { trigger: e.target.value })} /></label>
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Expected Behavior</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={path.expected_behavior} disabled={!canWrite || busy} placeholder="Expected agent behavior and verifier outcome" onChange={(e) => onEdit(path.id, { expected_behavior: e.target.value })} /></label>
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Failure Probes</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={path.failure_probes} disabled={!canWrite || busy} placeholder="Duplicate events, rate limits, partial writes" onChange={(e) => onEdit(path.id, { failure_probes: e.target.value })} /></label>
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
            </Tile>
          );
        })}</TileGrid>
      )}
    </div>
  );
}
