"use client";

import { Plus, Trash2 } from "lucide-react";

import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import type { EddBoard } from "@/data/edd-client";

import { EddEditorHeader, type EddSaveStatus } from "./edd-drafts";
import {
  boardEdges, boardNodes, EDD_LABEL, EDGE_KINDS, type EddEdgeRecord, type EddNodeRecord,
  humanToken, newEdgeId, newNodeId, NODE_KINDS, RUNTIME_MODES,
} from "./edd-types";

/** Editable architecture nodes and edges view. *board* already carries unsaved edits. */
export function EddBoardView({
  board, canWrite, dirty, status, onEditNode, onEditEdge, onSave, onDiscard,
}: {
  board: EddBoard; canWrite: boolean; dirty: boolean; status: EddSaveStatus;
  onEditNode: (id: string, patch: Partial<EddNodeRecord> | null) => void;
  onEditEdge: (id: string, patch: Partial<EddEdgeRecord> | null) => void;
  onSave: () => void; onDiscard: () => void;
}) {
  const nodes = boardNodes(board);
  const edges = boardEdges(board);
  const busy = Boolean(status.busy);
  const nodeIds = new Set(nodes.map((node) => node.id));
  const nodeKindIds = new Set<string>(NODE_KINDS.map((item) => item.id));
  const runtimeModeIds = new Set<string>(RUNTIME_MODES.map((item) => item.id));
  const edgeKindIds = new Set<string>(EDGE_KINDS.map((item) => item.id));

  /** Append a new architecture node to the unsaved board draft. */
  function addNode() {
    const id = newNodeId();
    onEditNode(id, {
      id, label: "New component", kind: "distributed_system", runtime_mode: "planned",
      description: "", seed_strategy: "none", seed_spec: "", db_source_hint: "",
      state_pack_id: "", recon_notes: "", origin: "manual",
    });
  }

  /** Append a new architecture edge connecting the first two nodes on the board. */
  function addEdge() {
    if (nodes.length < 2) return;
    const id = newEdgeId();
    onEditEdge(id, { id, source: nodes[0]!.id, target: nodes[1]!.id, kind: "calls_tool", label: "" });
  }

  return (
    <div className="grid min-w-0 gap-3">
      <EddEditorHeader
        title="Board Architecture" saveLabel="Save board" savedText="Board saved."
        canWrite={canWrite} dirty={dirty} status={status} onSave={onSave} onDiscard={onDiscard}
        badge={
          <div className="flex flex-wrap items-center gap-1.5">
            <Chip className="font-mono tabular-nums">{nodes.length} nodes</Chip>
            <Chip className="font-mono tabular-nums">{edges.length} edges</Chip>
          </div>
        }
        actions={canWrite ? (
          <>
            <button type="button" className="button-secondary gap-1.5" disabled={busy} onClick={addNode}>
              <Plus className="size-3.5" aria-hidden="true" />Add node
            </button>
            <button type="button" className="button-secondary gap-1.5" disabled={busy || nodes.length < 2} onClick={addEdge}>
              <Plus className="size-3.5" aria-hidden="true" />Add edge
            </button>
          </>
        ) : undefined}
      />

      <section aria-label="Board nodes" className="grid min-w-0 gap-2">
        <div className="flex items-center gap-2">
          <h3 className="text-[13px] font-semibold text-text">Nodes</h3>
          <Chip className="font-mono tabular-nums">{nodes.length}</Chip>
        </div>
        {nodes.length === 0 ? (
          <div className="surface-card p-6 text-center text-[12.5px] text-muted">No nodes on this board yet.</div>
        ) : (
          <TileGrid>
            {nodes.map((node) => {
              const runtimeMode = typeof node.runtime_mode === "string" && node.runtime_mode ? node.runtime_mode : "planned";
              return (
                <Tile key={node.id} expanded className="gap-3 p-4">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <input
                      aria-label={`Node label for ${node.id}`}
                      className="input min-w-[160px] flex-1 text-[13px] font-semibold"
                      value={node.label}
                      disabled={!canWrite || busy}
                      onChange={(e) => onEditNode(node.id, { label: e.target.value })}
                    />
                    <select
                      aria-label={`Kind for ${node.label || node.id}`}
                      className="input text-[12px]"
                      value={node.kind}
                      disabled={!canWrite || busy}
                      onChange={(e) => onEditNode(node.id, { kind: e.target.value })}
                    >
                      {NODE_KINDS.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                      {!nodeKindIds.has(node.kind) ? <option value={node.kind}>{humanToken(node.kind)}</option> : null}
                    </select>
                    <select
                      aria-label={`Runtime mode for ${node.label || node.id}`}
                      className="input text-[12px]"
                      value={runtimeMode}
                      disabled={!canWrite || busy}
                      onChange={(e) => onEditNode(node.id, { runtime_mode: e.target.value })}
                    >
                      {RUNTIME_MODES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                      {!runtimeModeIds.has(runtimeMode) ? <option value={runtimeMode}>{humanToken(runtimeMode)}</option> : null}
                    </select>
                    {node.seed_strategy !== "none" ? <Chip tone="accent">{humanToken(node.seed_strategy)}</Chip> : null}
                    {canWrite ? (
                      <button
                        type="button"
                        aria-label={`Delete node ${node.label || node.id}`}
                        className="button-secondary text-err"
                        disabled={busy}
                        onClick={() => onEditNode(node.id, null)}
                      >
                        <Trash2 className="size-3.5" aria-hidden="true" />
                      </button>
                    ) : null}
                  </div>
                  <label className="grid min-w-0 gap-1">
                    <span className={EDD_LABEL}>Description</span>
                    <textarea
                      rows={2}
                      aria-label={`Description for ${node.label || node.id}`}
                      className="input w-full min-w-0 text-[12px]"
                      value={typeof node.description === "string" ? node.description : ""}
                      disabled={!canWrite || busy}
                      placeholder="Role, interfaces, or constraints for this component"
                      onChange={(e) => onEditNode(node.id, { description: e.target.value })}
                    />
                  </label>
                </Tile>
              );
            })}
          </TileGrid>
        )}
      </section>

      <section aria-label="Board edges" className="grid min-w-0 gap-2">
        <div className="flex items-center gap-2">
          <h3 className="text-[13px] font-semibold text-text">Edges</h3>
          <Chip className="font-mono tabular-nums">{edges.length}</Chip>
        </div>
        {canWrite && nodes.length < 2 ? (
          <p className="text-[12px] text-muted">Add at least two nodes to connect an edge.</p>
        ) : null}
        {edges.length === 0 ? (
          <div className="surface-card p-6 text-center text-[12.5px] text-muted">No edges on this board yet.</div>
        ) : (
          <TileGrid>
            {edges.map((edge) => {
              const kind = edge.kind || "";
              return (
                <Tile key={edge.id} expanded className="gap-3 p-4">
                  <div className="grid min-w-0 grid-cols-1 gap-2 md:grid-cols-[1fr_1fr_1fr_1fr_auto] md:items-end">
                    <label className="grid min-w-0 gap-1">
                      <span className={EDD_LABEL}>Source</span>
                      <select
                        aria-label={`Source for edge ${edge.id}`}
                        className="input w-full min-w-0 text-[12px]"
                        value={edge.source}
                        disabled={!canWrite || busy}
                        onChange={(e) => onEditEdge(edge.id, { source: e.target.value })}
                      >
                        {!nodeIds.has(edge.source) ? <option value={edge.source}>{edge.source}</option> : null}
                        {nodes.map((node) => <option key={node.id} value={node.id}>{node.label || node.id}</option>)}
                      </select>
                    </label>
                    <label className="grid min-w-0 gap-1">
                      <span className={EDD_LABEL}>Target</span>
                      <select
                        aria-label={`Target for edge ${edge.id}`}
                        className="input w-full min-w-0 text-[12px]"
                        value={edge.target}
                        disabled={!canWrite || busy}
                        onChange={(e) => onEditEdge(edge.id, { target: e.target.value })}
                      >
                        {!nodeIds.has(edge.target) ? <option value={edge.target}>{edge.target}</option> : null}
                        {nodes.map((node) => <option key={node.id} value={node.id}>{node.label || node.id}</option>)}
                      </select>
                    </label>
                    <label className="grid min-w-0 gap-1">
                      <span className={EDD_LABEL}>Kind</span>
                      <select
                        aria-label={`Kind for edge ${edge.id}`}
                        className="input w-full min-w-0 text-[12px]"
                        value={kind}
                        disabled={!canWrite || busy}
                        onChange={(e) => onEditEdge(edge.id, { kind: e.target.value })}
                      >
                        {!kind ? <option value="">Unspecified</option> : null}
                        {EDGE_KINDS.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                        {kind && !edgeKindIds.has(kind) ? <option value={kind}>{humanToken(kind)}</option> : null}
                      </select>
                    </label>
                    <label className="grid min-w-0 gap-1">
                      <span className={EDD_LABEL}>Label</span>
                      <input
                        aria-label={`Label for edge ${edge.id}`}
                        className="input w-full min-w-0 text-[12px]"
                        value={edge.label || ""}
                        disabled={!canWrite || busy}
                        placeholder="Calls API, reads table…"
                        onChange={(e) => onEditEdge(edge.id, { label: e.target.value })}
                      />
                    </label>
                    {canWrite ? (
                      <button
                        type="button"
                        aria-label={`Delete edge ${edge.label || edge.id}`}
                        className="button-secondary text-err"
                        disabled={busy}
                        onClick={() => onEditEdge(edge.id, null)}
                      >
                        <Trash2 className="size-3.5" aria-hidden="true" />
                      </button>
                    ) : null}
                  </div>
                </Tile>
              );
            })}
          </TileGrid>
        )}
      </section>
    </div>
  );
}
