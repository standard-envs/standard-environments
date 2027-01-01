"use client";

import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import type { EddBoard } from "@/data/edd-client";

import { EddEditorHeader, type EddSaveStatus } from "./edd-drafts";
import { boardNodes, EDD_LABEL, type EddNodeRecord, humanToken, SEED_STRATEGIES } from "./edd-types";

/** Seeding choices for every node but sticky notes. *board* already carries the unsaved edits. */
export function EddSeedView({
  board, canWrite, dirty, status, onEdit, onSave, onDiscard, onOpenBrief, onOpenScaffold,
}: {
  board: EddBoard; canWrite: boolean; dirty: boolean; status: EddSaveStatus;
  onEdit: (id: string, patch: Partial<EddNodeRecord>) => void; onSave: () => void; onDiscard: () => void;
  onOpenBrief: () => void; onOpenScaffold: () => void;
}) {
  const candidates = boardNodes(board).filter((node) => node.kind !== "sticky_note");
  const configured = candidates.filter((node) => node.seed_strategy !== "none").length;
  const busy = Boolean(status.busy);

  return (
    <div className="grid min-w-0 gap-3">
      <EddEditorHeader
        title="Seed First" saveLabel="Save seeding" savedText="Seeding settings saved."
        canWrite={canWrite} dirty={dirty} status={status} onSave={onSave} onDiscard={onDiscard}
        badge={<Chip tone="accent" className="font-mono tabular-nums">{configured}/{candidates.length} configured</Chip>}
        actions={<>
          <button type="button" className="button-secondary" onClick={onOpenBrief}>Seed-First Brief</button>
          <button type="button" className="button-secondary" onClick={onOpenScaffold}>Validate &amp; Compose</button>
        </>}
      />

      {candidates.length === 0 ? (
        <div className="surface-card p-6 text-center text-[12.5px] text-muted">No seedable components on this board yet.</div>
      ) : (
        <TileGrid>
          {candidates.map((node) => (
            <Tile key={node.id} expanded className="gap-3 p-4">
              <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <strong className="min-w-0 break-words text-[13px] font-semibold text-text">{node.label}</strong>
                  <Chip>{humanToken(node.kind)}</Chip>
                  {node.runtime_mode ? <Chip tone="accent">{humanToken(String(node.runtime_mode))}</Chip> : null}
                </div>
                <select aria-label={`Seed strategy for ${node.label}`} className="input min-w-0 max-w-full text-[12px]" value={node.seed_strategy} disabled={!canWrite || busy} onChange={(e) => onEdit(node.id, { seed_strategy: e.target.value })}>
                  {SEED_STRATEGIES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
                </select>
              </div>
              {node.seed_strategy === "agent_fake_seed" ? (
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Fake Data Specification</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={node.seed_spec} disabled={!canWrite || busy} placeholder="Fixtures, events, rate-limit cases, or DB rows to synthesize" onChange={(e) => onEdit(node.id, { seed_spec: e.target.value })} /></label>
              ) : null}
              {node.seed_strategy === "borrow_real_db" ? (
                <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-2">
                  <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Database Source Hint</span><input className="input w-full min-w-0 font-mono text-[12px]" value={node.db_source_hint} disabled={!canWrite || busy} placeholder="Staging dump or sanitized snapshot reference" onChange={(e) => onEdit(node.id, { db_source_hint: e.target.value })} /></label>
                  <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Sanitization / Subset Notes</span><input className="input w-full min-w-0 text-[12px]" value={node.seed_spec} disabled={!canWrite || busy} placeholder="Subset window and fields to scrub" onChange={(e) => onEdit(node.id, { seed_spec: e.target.value })} /></label>
                </div>
              ) : null}
              {node.seed_strategy === "state_pack" ? (
                <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-2">
                  <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>State Pack ID</span><input className="input w-full min-w-0 font-mono text-[12px]" value={node.state_pack_id} disabled={!canWrite || busy} placeholder="pack_..." onChange={(e) => onEdit(node.id, { state_pack_id: e.target.value })} /></label>
                  <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Override / Extra Fixture Notes</span><input className="input w-full min-w-0 text-[12px]" value={node.seed_spec} disabled={!canWrite || busy} placeholder="Optional records layered on top of this State Pack" onChange={(e) => onEdit(node.id, { seed_spec: e.target.value })} /></label>
                </div>
              ) : null}
              {node.seed_strategy === "recon_snapshot" ? (
                <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Reconnaissance Notes</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={node.recon_notes} disabled={!canWrite || busy} placeholder="Read-only capture instructions for this system" onChange={(e) => onEdit(node.id, { recon_notes: e.target.value })} /></label>
              ) : null}
            </Tile>
          ))}
        </TileGrid>
      )}
    </div>
  );
}
