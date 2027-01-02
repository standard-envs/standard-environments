"use client";

import { Archive, FolderPlus, RefreshCw, Send, Trash2 } from "lucide-react";
import Link from "next/link";
import { type ReactNode, useState } from "react";
import { z } from "zod";

import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import { Failure } from "@/components/workflow-refinement";
import { EvalPlannerConflictError, type EvalPlan, type EvalPlanDetail, type EvalPlanSummary } from "@/data/eval-planner-client";
import { ARTIFACT_ID_PATTERN, EvalArtifactConflictError, type SaveEvalPlanArtifactRequest } from "@/data/refinement-client";

import { artifactWriteFailure } from "../eval-artifact-write";
import { failureMessage } from "./eval-planner-writes";

const VIEWS = [
  ["scope", "Scope & Situation"], ["canvas", "Canvas"], ["convert", "Convert & Gaps"],
  ["seeds", "Seeds & Grabbers"], ["export", "Rehearse & Export"], ["catalog", "App library"],
] as const;
export type View = (typeof VIEWS)[number][0];

/** Links saved before the tabs were renamed (STA-2183). */
const OLD_VIEWS = new Map<string | null, View>([["plan", "scope"], ["traces", "scope"], ["previews", "export"]]);

/** Read a `?view=` value, sending an old name to its new tab and an unknown one to the first. */
export function viewFrom(requested: string | null): View {
  return VIEWS.find(([value]) => value === requested)?.[0] ?? OLD_VIEWS.get(requested) ?? "scope";
}

/** A failed save, the request a retry sends again, and whether it was meant for the Eval Builder. */
export type SaveState = { error: Error; retry?: SaveEvalPlanArtifactRequest; builder: boolean };

const count = z.number().int().nonnegative();
const text = z.string().optional().catch(undefined);
const planFacts = z.object({
  sources: z.array(z.object({ name: text })).catch([]),
  graph: z.object({ nodes: z.array(z.object({ kind: text, scope: text })) }).catch({ nodes: [] }),
  conversion: z.object({ gap_count: count.optional() }).nullish().catch(undefined),
  seed_plan: z.object({ recommended_schedule: text }).nullish().catch(undefined),
  checks: z.array(z.object({ status: text })).catch([]),
  builder_scaffold: z.object({}).nullish().catch(undefined),
  eval_artifact: z.object({ id: z.string().regex(ARTIFACT_ID_PATTERN), revision: z.string() }).nullish().catch(undefined),
});
const listCounts = z.object({ node_count: count, in_scope_count: count, gap_count: count.nullish() });

/** Count what the tabs and notices show of one plan; notes are not components. */
export function summarize(plan: EvalPlan) {
  const facts = planFacts.parse(plan);
  const components = facts.graph.nodes.filter((node) => node.kind !== "human_note");
  return {
    sources: facts.sources.map((source, index) => source.name || `Source ${index + 1}`),
    total: components.length,
    inScope: components.filter((node) => node.scope !== "out_of_scope").length,
    notes: facts.graph.nodes.length - components.length,
    gaps: facts.conversion?.gap_count,
    liveCapture: facts.seed_plan?.recommended_schedule === "run_start_or_daily_capture",
    checks: facts.checks.length,
    verified: facts.checks.filter((check) => check.status === "verified").length,
    scaffold: !!facts.builder_scaffold,
    saved: facts.eval_artifact,
  };
}

/** Write a count with its noun. */
function counted(value: number, noun: string) {
  return `${value.toLocaleString("en-US")} ${noun}${value === 1 ? "" : "s"}`;
}

/** Name a plan with the counts the list reported for it. */
function optionLabel(plan: EvalPlanSummary) {
  const name = plan.name || plan.id;
  const facts = listCounts.safeParse(plan).data;
  if (!facts) return name;
  const gaps = facts.gap_count == null ? "" : ` · ${counted(facts.gap_count, "gap")}`;
  return `${name} (${facts.in_scope_count}/${facts.node_count} in scope${gaps})`;
}

/** The chips beside each tab's name; a count the service did not report has none. */
function badges(facts: ReturnType<typeof summarize> | undefined, catalogTotal: number | undefined) {
  const found = new Map<View, [string, ChipProps["tone"]][]>();
  if (catalogTotal !== undefined) found.set("catalog", [[catalogTotal.toLocaleString("en-US"), "neutral"]]);
  if (!facts) return found;
  found.set("scope", [[`${facts.inScope}/${facts.total}`, "accent"]]);
  found.set("canvas", [[`${facts.inScope}`, "neutral"]]);
  if (facts.notes) found.get("canvas")!.push([counted(facts.notes, "note"), "neutral"]);
  if (facts.gaps !== undefined) found.set("convert", [facts.gaps ? [counted(facts.gaps, "gap"), "err"] : ["Ready", "ok"]]);
  if (facts.liveCapture) found.set("seeds", [["Live capture", "warn"]]);
  const verified = facts.checks > 0 && facts.verified === facts.checks;
  found.set("export", [facts.scaffold ? ["Scaffold saved", "ok"] : [`${facts.verified}/${facts.checks}`, verified ? "ok" : "neutral"]]);
  return found;
}

/** Choose a plan, act on it and move between its tabs. */
export function EvalPlannerHeader({ plans, loading, id, detail, view, empty, catalogTotal, creating, actions, children, onPlan, onView, onNew }: {
  plans?: EvalPlanSummary[]; loading: boolean; id: string | null; detail?: EvalPlanDetail; view: View;
  /** No plan exists, so only the App library has something to show. */
  empty: boolean;
  catalogTotal?: number; creating: boolean; actions?: ReactNode; children?: ReactNode;
  onPlan: (plan: string) => void; onView: (view: View) => void; onNew: () => void;
}) {
  const facts = detail && summarize(detail.plan);
  const chips = badges(facts, catalogTotal);
  return (
    <div className="surface-card grid min-w-0 gap-3 p-4">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        {loading && <span role="status" className="text-sm text-muted">Loading plans…</span>}
        {plans?.length === 0 && id === null && <span className="text-sm text-muted">No plans yet.</span>}
        {plans && (plans.length > 0 || id !== null) && (
          <select aria-label="Eval plan" className="input min-w-0 max-w-full text-sm" value={id ?? ""}
            onChange={(event) => onPlan(event.target.value)}>
            <option value="" disabled>Choose a plan</option>
            {id && !plans.some((plan) => plan.id === id) && <option value={id}>{id}</option>}
            {plans.map((plan) => <option key={plan.id} value={plan.id}>{optionLabel(plan)}</option>)}
          </select>
        )}
        {!creating && <Button variant={empty ? "primary" : "secondary"} onClick={onNew}><FolderPlus size={13} aria-hidden /> New plan</Button>}
        {actions}
      </div>
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-3">
        <div role="group" aria-label="Eval planner views" className="flex min-w-0 flex-wrap gap-1">
          {VIEWS.filter(([value]) => !empty || value === "catalog").map(([value, label]) => (
            <Button key={value} aria-pressed={value === view} variant="ghost"
              className={value === view ? "bg-accent-dim font-bold text-accent hover:bg-accent-dim hover:text-accent" : "font-bold"}
              onClick={() => onView(value)}>
              {label}{" "}
              {chips.get(value)?.map(([text, tone]) => <Chip key={text} tone={tone} className="tabular-nums">{text}</Chip>)}
            </Button>
          ))}
        </div>
        {facts && facts.sources.length > 0 && (
          <ul aria-label="Repositories in this plan" className="flex min-w-0 flex-wrap gap-1">
            {facts.sources.map((name, index) => (
              <li key={index} className="min-w-0"><Chip className="max-w-full whitespace-normal break-all font-mono">{name}</Chip></li>
            ))}
          </ul>
        )}
      </div>
      {children}
    </div>
  );
}

/** Act on the open plan's version, with each failed write's recovery beside the buttons. */
export function PlanActions({ detail, state, busy, scoping, sourcesOpen, scanning, deleteError, onSources, onBrief, onSave, onDelete, onReload }: {
  detail: EvalPlanDetail; state?: SaveState; busy: boolean;
  /** Unapplied scope changes make Apply scope the main action. */
  scoping: boolean;
  sourcesOpen: boolean; scanning: boolean; deleteError?: Error | null;
  onSources: () => void; onBrief: () => void; onSave: (builder: boolean) => void;
  onDelete: (version: number) => void; onReload: () => Promise<boolean>;
}) {
  const { plan, version } = detail;
  const { saved, sources } = summarize(plan);
  const [confirming, setConfirming] = useState<number | null>(null);
  const conflict = state?.error instanceof EvalArtifactConflictError ||
    (deleteError instanceof EvalPlannerConflictError && deleteError.conflict.error === "newer_version");
  const held = busy || conflict;

  /** A fresh read requires a new confirmation. */
  async function reload() {
    if (await onReload()) setConfirming(null);
  }

  return (
    <>
      <Button variant="secondary" aria-expanded={sourcesOpen} disabled={scanning} onClick={onSources}>
        <RefreshCw size={13} aria-hidden /> Sources ({sources.length})
      </Button>
      <Button variant="secondary" onClick={onBrief}><Send size={13} aria-hidden /> Deep scan brief</Button>
      <Button variant="secondary" disabled={held || !!state?.retry} onClick={() => onSave(false)}>
        <Archive size={13} aria-hidden /> {saved ? "Update in Evals" : "Save to Evals"}
      </Button>
      <Button variant={scoping ? "secondary" : "primary"} disabled={held || !!state?.retry} onClick={() => onSave(true)}>
        <Send size={13} aria-hidden /> Save for Eval Builder
      </Button>
      <Button variant="danger-soft" size="icon" aria-label="Delete plan" title="Delete plan" disabled={held || confirming !== null}
        onClick={() => setConfirming(version)}>
        <Trash2 size={13} aria-hidden />
      </Button>
      <span className="font-mono text-xs text-muted">Version {version}</span>
      {saved && (
        <Link className="font-mono text-xs text-accent hover:underline" title={saved.revision}
          href={`/tasks?section=eval-library&view=artifacts&artifactSection=eval-plans&artifact=${encodeURIComponent(saved.id)}`}>
          Saved in Evals · rev {saved.revision.slice(0, 8)}
        </Link>
      )}
      {(state || deleteError) && (
        <div className="flex min-w-0 basis-full flex-wrap items-center gap-2">
          {state && <Failure text={artifactWriteFailure(state.error).message} />}
          {state?.retry && state.retry.expected_version !== version && (
            <p className="text-sm text-err">Retry uses version {state.retry.expected_version}.</p>
          )}
          {deleteError && <Failure text={failureMessage(deleteError)} />}
          {state?.retry && !conflict && <Button disabled={busy} onClick={() => onSave(state.builder)}>Retry save</Button>}
          {conflict && <Button onClick={reload}>Reload plan</Button>}
        </div>
      )}
      {!conflict && confirming !== null && (
        <div role="group" aria-label="Confirm plan deletion" className="flex min-w-0 basis-full flex-wrap items-center gap-2">
          <p className="min-w-0 break-words text-sm text-err">Delete {plan.name || plan.id} version {confirming} permanently?</p>
          <Button variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancel</Button>
          <Button variant="danger" disabled={busy} onClick={() => onDelete(confirming)}>Confirm delete</Button>
        </div>
      )}
    </>
  );
}

/** Say what a scan or save did until the owner dismisses it. */
export function PlanNotice({ children, onDismiss }: { children: ReactNode; onDismiss: () => void }) {
  return (
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-lg bg-ok-dim px-3 py-2 text-sm">
      <div role="status" className="min-w-0 break-words text-ok">{children}</div>
      <Button variant="ghost" size="sm" onClick={onDismiss}>Dismiss</Button>
    </div>
  );
}
