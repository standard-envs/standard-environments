"use client";

import { useState } from "react";

import { Chip } from "@/components/ui/chip";
import { Failure } from "@/components/workflow-refinement";
import type { EddBoard } from "@/data/edd-client";

import { boardNodes, EDD_LABEL, eddErrorMessage, type EddNodeRecord, humanToken, SEED_STRATEGIES } from "./edd-types";

interface SeedPatch {
  seed_strategy: string; seed_spec: string; db_source_hint: string; state_pack_id: string; recon_notes: string;
}

const EMPTY_SEED: SeedPatch = { seed_strategy: "none", seed_spec: "", db_source_hint: "", state_pack_id: "", recon_notes: "" };

/** Build the editable seed map for all non-sticky-note nodes. */
function seedMapOf(nodes: readonly EddNodeRecord[]): Record<string, SeedPatch> {
  const out: Record<string, SeedPatch> = {};
  for (const node of nodes) {
    if (node.kind === "sticky_note") continue;
    out[node.id] = {
      seed_strategy: typeof node.seed_strategy === "string" ? node.seed_strategy : "none",
      seed_spec: typeof node.seed_spec === "string" ? node.seed_spec : "",
      db_source_hint: typeof node.db_source_hint === "string" ? node.db_source_hint : "",
      state_pack_id: typeof node.state_pack_id === "string" ? node.state_pack_id : "",
      recon_notes: typeof node.recon_notes === "string" ? node.recon_notes : "",
    };
  }
  return out;
}

/** Seed-First configuration cards for every non-`sticky_note` node with explicit Save. */
export function EddSeedView({
  board, canWrite, onSave, onOpenBrief, onOpenScaffold,
}: {
  board: EddBoard; canWrite: boolean; onSave: (nextBoard: EddBoard) => Promise<EddBoard>;
  onOpenBrief: () => void; onOpenScaffold: () => void;
}) {
  const allNodes = boardNodes(board);
  const candidates = allNodes.filter((node) => node.kind !== "sticky_note");
  const serverUpdatedAt = typeof board.updated_at === "string" ? board.updated_at : "";
  const [draft, setDraft] = useState<Record<string, SeedPatch>>(() => seedMapOf(allNodes));
  const [baseUpdatedAt, setBaseUpdatedAt] = useState(serverUpdatedAt);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [savedNotice, setSavedNotice] = useState(false);

  if (!dirty && serverUpdatedAt !== baseUpdatedAt) {
    setDraft(seedMapOf(allNodes));
    setBaseUpdatedAt(serverUpdatedAt);
  }
  const staleServer = dirty && serverUpdatedAt !== baseUpdatedAt;
  const configured = candidates.filter((node) => (draft[node.id]?.seed_strategy ?? "none") !== "none").length;

  /** Apply a seed field edit for one node. */
  function patchNode(nodeId: string, patch: Partial<SeedPatch>) {
    setDraft((cur) => ({ ...cur, [nodeId]: { ...(cur[nodeId] ?? EMPTY_SEED), ...patch } }));
    setDirty(true);
    setSavedNotice(false);
  }

  /** Discard local seed edits and reload from the latest server snapshot. */
  function discard() {
    setDraft(seedMapOf(allNodes));
    setBaseUpdatedAt(serverUpdatedAt);
    setDirty(false);
    setError(undefined);
    setSavedNotice(false);
  }

  /** Save node seed strategies back into the full board document. */
  async function save() {
    if (!canWrite || busy) return;
    setBusy(true);
    setError(undefined);
    setSavedNotice(false);
    try {
      const graph = board.graph && typeof board.graph === "object" && !Array.isArray(board.graph) ? (board.graph as Record<string, unknown>) : {};
      const rawNodes = Array.isArray(graph.nodes) ? graph.nodes : [];
      const nextNodes = rawNodes.map((raw) => {
        if (!raw || typeof raw !== "object" || Array.isArray(raw)) return raw;
        const entry = raw as Record<string, unknown>;
        const patch = typeof entry.id === "string" ? draft[entry.id] : undefined;
        return patch ? { ...entry, ...patch, state_pack_id: patch.state_pack_id.trim() || null } : entry;
      });
      const updated = await onSave({ ...board, graph: { ...graph, nodes: nextNodes } });
      setDraft(seedMapOf(boardNodes(updated)));
      setBaseUpdatedAt(typeof updated.updated_at === "string" ? updated.updated_at : serverUpdatedAt);
      setDirty(false);
      setSavedNotice(true);
    } catch (err) {
      setError(eddErrorMessage(err, "Could not save seeding settings."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid min-w-0 gap-3">
      <div className="surface-card grid min-w-0 gap-3 p-4">
        <div className="flex min-w-0 flex-wrap items-start justify-between gap-3">
          <div className="grid min-w-0 gap-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-[14px] font-semibold text-text">Seed First</h2>
              <Chip tone="accent" className="font-mono tabular-nums">{configured}/{candidates.length} configured</Chip>
            </div>
            <p className="text-[12.5px] text-muted">Choose how each system is seeded before running the agent workflow.</p>
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <button type="button" className="button-secondary" onClick={onOpenBrief}>Seed-First Brief</button>
            <button type="button" className="button-secondary" onClick={onOpenScaffold}>Validate &amp; Compose</button>
            {canWrite && dirty ? <button type="button" className="button-secondary" disabled={busy} onClick={discard}>Discard</button> : null}
            {canWrite ? <button type="button" className="button-primary" disabled={busy || !dirty} onClick={() => void save()}>{busy ? "Saving…" : "Save seeding"}</button> : null}
          </div>
        </div>
        {staleServer ? <p role="status" className="font-mono text-[11px] text-warn">This board changed elsewhere while you were editing. Discard to reload, or save to overwrite.</p> : null}
        {error ? <Failure text={error} /> : null}
        {savedNotice && !dirty ? <p role="status" className="font-mono text-[11px] text-ok">Seeding settings saved.</p> : null}
      </div>

      {candidates.length === 0 ? (
        <div className="surface-card p-6 text-center text-[12.5px] text-muted">No seedable components on this board yet.</div>
      ) : (
        candidates.map((node) => {
          const patch = draft[node.id] ?? EMPTY_SEED;
          return (
            // eslint-disable-next-line tiles/tile-card -- Full-width editable node seeding form row.
            <article key={node.id} className="surface-card grid min-w-0 gap-3 p-4">
              <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <strong className="min-w-0 break-words text-[13px] font-semibold text-text">{node.label}</strong>
                  <Chip>{humanToken(node.kind)}</Chip>
                  {node.runtime_mode ? <Chip tone="accent">{humanToken(String(node.runtime_mode))}</Chip> : null}
                </div>
                <select aria-label={`Seed strategy for ${node.label}`} className="input min-w-0 max-w-full text-[12px]" value={patch.seed_strategy} disabled={!canWrite || busy} onChange={(e) => patchNode(node.id, { seed_strategy: e.target.value })}>
                  {SEED_STRATEGIES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                </select>
              </div>
              {patch.seed_strategy === "agent_fake_seed" ? (
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Fake Data Specification</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={patch.seed_spec} disabled={!canWrite || busy} placeholder="Fixtures, events, rate-limit cases, or DB rows to synthesize" onChange={(e) => patchNode(node.id, { seed_spec: e.target.value })} /></label>
              ) : null}
              {patch.seed_strategy === "borrow_real_db" ? (
                <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-2">
                  <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Database Source Hint</span><input className="input w-full min-w-0 font-mono text-[12px]" value={patch.db_source_hint} disabled={!canWrite || busy} placeholder="Staging dump or sanitized snapshot reference" onChange={(e) => patchNode(node.id, { db_source_hint: e.target.value })} /></label>
                  <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Sanitization / Subset Notes</span><input className="input w-full min-w-0 text-[12px]" value={patch.seed_spec} disabled={!canWrite || busy} placeholder="Subset window and fields to scrub" onChange={(e) => patchNode(node.id, { seed_spec: e.target.value })} /></label>
                </div>
              ) : null}
              {patch.seed_strategy === "state_pack" ? (
                <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-2">
                  <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>State Pack ID</span><input className="input w-full min-w-0 font-mono text-[12px]" value={patch.state_pack_id} disabled={!canWrite || busy} placeholder="pack_..." onChange={(e) => patchNode(node.id, { state_pack_id: e.target.value })} /></label>
                  <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Override / Extra Fixture Notes</span><input className="input w-full min-w-0 text-[12px]" value={patch.seed_spec} disabled={!canWrite || busy} placeholder="Optional records layered on top of this State Pack" onChange={(e) => patchNode(node.id, { seed_spec: e.target.value })} /></label>
                </div>
              ) : null}
              {patch.seed_strategy === "recon_snapshot" ? (
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Reconnaissance Notes</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={patch.recon_notes} disabled={!canWrite || busy} placeholder="Read-only capture instructions for this system" onChange={(e) => patchNode(node.id, { recon_notes: e.target.value })} /></label>
              ) : null}
            </article>
          );
        })
      )}
    </div>
  );
}
