"use client";

import { Plus } from "lucide-react";
import type { FormEvent } from "react";

import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { Failure } from "@/components/workflow-refinement";
import type { EddBoard, EddBriefStage } from "@/data/edd-client";

import type { EddLogDraft, EddSaveStatus } from "./edd-drafts";
import {
  boardIterations, boardPaths, BRIEF_STAGES, EDD_LABEL,
  DEFAULT_PATH_RESULT, humanToken, ITERATION_PHASES, PATH_RESULT_VALUES, toneForStatus,
} from "./edd-types";

/** Stage briefs, iteration logging form, and reverse-chronological journal for an EDD board. */
export function EddAgentLoopView({
  board, canWrite, draft, dirty, status, onEdit, onSubmit, onDiscard, onOpenBrief,
}: {
  board: EddBoard; canWrite: boolean; draft: EddLogDraft; dirty: boolean; status: EddSaveStatus;
  onEdit: (patch: Partial<EddLogDraft>) => void; onSubmit: () => void; onDiscard: () => void; onOpenBrief: (stage: EddBriefStage) => void;
}) {
  const paths = boardPaths(board);
  const iterations = [...boardIterations(board)].reverse();
  const busy = Boolean(status.busy);
  const empty = !draft.summary.trim() && !draft.what_broke.trim();

  /** Submit the form once it says what was run or what broke. */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (canWrite && !busy && !empty) onSubmit();
  }

  return (
    <div className="grid min-w-0 gap-3">
      <section aria-label="Stage briefs" className="grid min-w-0 gap-2.5">
        <h2 className="text-[14px] font-semibold text-text">Stage Briefs</h2>
        <TileGrid>
          {BRIEF_STAGES.map((stage) => (
            <Tile key={stage.id} className="justify-between gap-2 p-4">
              <div className="grid min-w-0 gap-1">
                <strong className="text-[12.5px] font-semibold text-text">{stage.title}</strong>
                <p className="text-[12px] text-muted">{stage.desc}</p>
              </div>
              <button type="button" className="button-secondary self-start" onClick={() => onOpenBrief(stage.id)}>Open brief</button>
            </Tile>
          ))}
        </TileGrid>
      </section>

      <section aria-label="Log iteration" className="surface-card grid min-w-0 gap-3 p-4">
        <h2 className="text-[14px] font-semibold text-text">Log Iteration</h2>
        <form className="grid min-w-0 gap-3" onSubmit={submit}>
          <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-4">
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Phase</span><select className="input w-full min-w-0 text-[12px]" value={draft.phase} disabled={!canWrite || busy} onChange={(e) => onEdit({ phase: e.target.value })}>{ITERATION_PHASES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}</select></label>
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Model / Harness</span><input className="input w-full min-w-0 text-[12px]" value={draft.model_used} disabled={!canWrite || busy} placeholder="Model or harness name" onChange={(e) => onEdit({ model_used: e.target.value })} /></label>
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Linked Eval ID</span><input className="input w-full min-w-0 font-mono text-[12px]" value={draft.linked_eval_id} disabled={!canWrite || busy} placeholder="Optional eval id" onChange={(e) => onEdit({ linked_eval_id: e.target.value })} /></label>
            <div className="grid min-w-0 grid-cols-2 gap-2">
              <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Session ID</span><input className="input w-full min-w-0 font-mono text-[12px]" value={draft.linked_session_id} disabled={!canWrite || busy} placeholder="Optional" onChange={(e) => onEdit({ linked_session_id: e.target.value })} /></label>
              <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>State Pack ID</span><input className="input w-full min-w-0 font-mono text-[12px]" value={draft.linked_state_pack_id} disabled={!canWrite || busy} placeholder="Optional" onChange={(e) => onEdit({ linked_state_pack_id: e.target.value })} /></label>
            </div>
          </div>
          <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-3">
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Summary</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={draft.summary} disabled={!canWrite || busy} placeholder="What we ran or changed" onChange={(e) => onEdit({ summary: e.target.value })} /></label>
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>What Broke</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={draft.what_broke} disabled={!canWrite || busy} placeholder="Failure mode observed" onChange={(e) => onEdit({ what_broke: e.target.value })} /></label>
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Fix Plan</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={draft.fix_plan} disabled={!canWrite || busy} placeholder="Next experiment or fix" onChange={(e) => onEdit({ fix_plan: e.target.value })} /></label>
          </div>
          {paths.length > 0 ? (
            <div className="grid min-w-0 gap-1.5">
              <span className={EDD_LABEL}>Path Outcomes</span>
              <div className="flex min-w-0 flex-wrap gap-2">
                {paths.map((path) => (
                  <label key={path.id} className="flex min-w-0 items-center gap-1.5 text-[12px] text-muted">
                    <span className="min-w-0 break-words">{path.name || path.id}</span>
                    <select aria-label={`Outcome for ${path.name || path.id}`} className="input text-[12px]" value={draft.path_results[path.id] ?? DEFAULT_PATH_RESULT} disabled={!canWrite || busy} onChange={(e) => onEdit({ path_results: { ...draft.path_results, [path.id]: e.target.value } })}>
                      {PATH_RESULT_VALUES.map((val) => <option key={val} value={val}>{val}</option>)}
                    </select>
                  </label>
                ))}
              </div>
            </div>
          ) : null}
          {status.error ? <Failure text={status.error} /> : null}
          {canWrite ? (
            <div className="flex justify-end gap-2">
              {dirty && <button type="button" className="button-secondary" disabled={busy} onClick={onDiscard}>Discard iteration draft</button>}
              <button type="submit" className="button-primary gap-1.5" disabled={busy || empty}>
                <Plus className="size-3.5" aria-hidden="true" />{busy ? "Logging…" : "Log iteration"}
              </button>
            </div>
          ) : null}
        </form>
      </section>

      <section aria-label="Iteration journal" className="surface-card grid min-w-0 gap-3 p-4">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-[14px] font-semibold text-text">Iteration Journal</h2>
          <Chip className="font-mono tabular-nums">{iterations.length}</Chip>
        </div>
        {iterations.length === 0 ? (
          <p className="text-[12.5px] text-muted">No iterations logged yet.</p>
        ) : (
          <ul className="divide-y divide-border-soft">
            {iterations.map((entry) => (
              <li key={entry.id} className="grid min-w-0 gap-1.5 py-3 first:pt-0 last:pb-0">
                <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                    <span className="font-mono text-[12px] font-semibold tabular-nums text-text">{typeof entry.version === "number" ? `v${entry.version}` : entry.id}</span>
                    {entry.phase ? <Chip tone="accent">{humanToken(entry.phase)}</Chip> : null}
                    {entry.model_used ? <Chip tone="model">{entry.model_used}</Chip> : null}
                  </div>
                  {entry.created_at ? <span className="font-mono text-[10.5px] tabular-nums text-faint">{entry.created_at}</span> : null}
                </div>
                {entry.summary ? <p className="text-[12.5px] text-text">{entry.summary}</p> : null}
                {entry.what_broke ? <p className="text-[12px] text-err">Broke: {entry.what_broke}</p> : null}
                {entry.fix_plan ? <p className="text-[12px] text-ok">Fix: {entry.fix_plan}</p> : null}
                <div className="flex min-w-0 flex-wrap gap-1.5">
                  {entry.path_results ? Object.entries(entry.path_results).map(([pid, outcome]) => <Chip key={pid} tone={toneForStatus(outcome)}>{paths.find((item) => item.id === pid)?.name || pid}: {outcome}</Chip>) : null}
                  {entry.linked_eval_id ? <Chip className="font-mono">Eval: {entry.linked_eval_id}</Chip> : null}
                  {entry.linked_session_id ? <Chip className="font-mono">Session: {entry.linked_session_id}</Chip> : null}
                  {entry.linked_state_pack_id ? <Chip className="font-mono">Pack: {entry.linked_state_pack_id}</Chip> : null}
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
