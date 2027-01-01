"use client";

import { Plus } from "lucide-react";
import { type FormEvent, useState } from "react";

import { Chip } from "@/components/ui/chip";
import { Failure } from "@/components/workflow-refinement";
import type { EddBoard, EddBriefStage, LogEddIterationInput } from "@/data/edd-client";

import {
  boardIterations, boardPaths, BRIEF_STAGES, EDD_LABEL, eddErrorMessage,
  humanToken, ITERATION_PHASES, PATH_RESULT_VALUES, toneForStatus,
} from "./edd-types";

/** Stage briefs, iteration logging form, and reverse-chronological journal for an EDD board. */
export function EddAgentLoopView({
  board, canWrite, onOpenBrief, onLogIteration,
}: {
  board: EddBoard; canWrite: boolean;
  onOpenBrief: (stage: EddBriefStage) => void;
  onLogIteration: (input: LogEddIterationInput) => Promise<EddBoard>;
}) {
  const paths = boardPaths(board);
  const iterations = [...boardIterations(board)].reverse();
  const [phase, setPhase] = useState("run_eval");
  const [modelUsed, setModelUsed] = useState("");
  const [summary, setSummary] = useState("");
  const [whatBroke, setWhatBroke] = useState("");
  const [fixPlan, setFixPlan] = useState("");
  const [linkedEvalId, setLinkedEvalId] = useState("");
  const [linkedSessionId, setLinkedSessionId] = useState("");
  const [linkedStatePackId, setLinkedStatePackId] = useState("");
  const [pathResults, setPathResults] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();

  /** Submit a new iteration entry and clear only the note fields on success. */
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canWrite || busy || (!summary.trim() && !whatBroke.trim())) return;
    setBusy(true);
    setError(undefined);
    try {
      await onLogIteration({
        phase, model_used: modelUsed.trim(), summary: summary.trim(), what_broke: whatBroke.trim(), fix_plan: fixPlan.trim(),
        path_results: Object.keys(pathResults).length > 0 ? pathResults : null,
        linked_eval_id: linkedEvalId.trim() || null, linked_session_id: linkedSessionId.trim() || null, linked_state_pack_id: linkedStatePackId.trim() || null,
      });
      setSummary("");
      setWhatBroke("");
      setFixPlan("");
      setPathResults({});
    } catch (err) {
      setError(eddErrorMessage(err, "Could not log iteration."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid min-w-0 gap-3">
      <section aria-label="Stage briefs" className="surface-card grid min-w-0 gap-3 p-4">
        <div className="grid min-w-0 gap-1">
          <h2 className="text-[14px] font-semibold text-text">Stage Briefs</h2>
          <p className="text-[12.5px] text-muted">Preview a generated brief for any stage of the loop. Nothing is stored or changed when opening a brief.</p>
        </div>
        <div className="grid min-w-0 grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
          {BRIEF_STAGES.map((stage) => (
            <div key={stage.id} className="grid min-w-0 content-between gap-2 rounded-[10px] border border-border-soft bg-elev p-3">
              <div className="grid min-w-0 gap-1">
                <strong className="text-[12.5px] font-semibold text-text">{stage.title}</strong>
                <p className="text-[12px] text-muted">{stage.desc}</p>
              </div>
              <button type="button" className="button-secondary justify-self-start" onClick={() => onOpenBrief(stage.id)}>Open brief</button>
            </div>
          ))}
        </div>
      </section>

      <section aria-label="Log iteration" className="surface-card grid min-w-0 gap-3 p-4">
        <h2 className="text-[14px] font-semibold text-text">Log Iteration</h2>
        <form className="grid min-w-0 gap-3" onSubmit={(e) => void submit(e)}>
          <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-4">
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Phase</span><select className="input w-full min-w-0 text-[12px]" value={phase} disabled={!canWrite || busy} onChange={(e) => setPhase(e.target.value)}>{ITERATION_PHASES.map((opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}</select></label>
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Model / Harness</span><input className="input w-full min-w-0 text-[12px]" value={modelUsed} disabled={!canWrite || busy} placeholder="Model or harness name" onChange={(e) => setModelUsed(e.target.value)} /></label>
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Linked Eval ID</span><input className="input w-full min-w-0 font-mono text-[12px]" value={linkedEvalId} disabled={!canWrite || busy} placeholder="Optional eval id" onChange={(e) => setLinkedEvalId(e.target.value)} /></label>
            <div className="grid min-w-0 grid-cols-2 gap-2">
              <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Session ID</span><input className="input w-full min-w-0 font-mono text-[12px]" value={linkedSessionId} disabled={!canWrite || busy} placeholder="Optional" onChange={(e) => setLinkedSessionId(e.target.value)} /></label>
              <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>State Pack ID</span><input className="input w-full min-w-0 font-mono text-[12px]" value={linkedStatePackId} disabled={!canWrite || busy} placeholder="Optional" onChange={(e) => setLinkedStatePackId(e.target.value)} /></label>
            </div>
          </div>
          <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-3">
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Summary</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={summary} disabled={!canWrite || busy} placeholder="What we ran or changed" onChange={(e) => setSummary(e.target.value)} /></label>
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>What Broke</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={whatBroke} disabled={!canWrite || busy} placeholder="Failure mode observed" onChange={(e) => setWhatBroke(e.target.value)} /></label>
            <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Fix Plan</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={fixPlan} disabled={!canWrite || busy} placeholder="Next experiment or fix" onChange={(e) => setFixPlan(e.target.value)} /></label>
          </div>
          {paths.length > 0 ? (
            <div className="grid min-w-0 gap-1.5">
              <span className={EDD_LABEL}>Path Outcomes</span>
              <div className="flex min-w-0 flex-wrap gap-2">
                {paths.map((path) => (
                  <label key={path.id} className="flex min-w-0 items-center gap-1.5 text-[12px] text-muted">
                    <span className="min-w-0 break-words">{path.name || path.id}</span>
                    <select aria-label={`Outcome for ${path.name || path.id}`} className="input text-[12px]" value={pathResults[path.id] ?? "untested"} disabled={!canWrite || busy} onChange={(e) => setPathResults((cur) => ({ ...cur, [path.id]: e.target.value }))}>
                      {PATH_RESULT_VALUES.map((val) => <option key={val} value={val}>{val}</option>)}
                    </select>
                  </label>
                ))}
              </div>
            </div>
          ) : null}
          {error ? <Failure text={error} /> : null}
          {canWrite ? (
            <div className="flex justify-end">
              <button type="submit" className="button-primary gap-1.5" disabled={busy || (!summary.trim() && !whatBroke.trim())}>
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
