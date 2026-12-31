"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { useState } from "react";

import { MeasuredRows } from "@/components/measured-verdicts";
import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import type { AnalysisStatus } from "@/data/analyses-client";
import { dismissIssue, issuesQuery, type ImprovementIssue, type IssueState } from "@/data/improvement-issues";
import type { BenchmarkSource } from "@/data/run-groups-client";
import { useIdentity } from "@/lib/identity";
import { replaceUrl } from "@/lib/url-view";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { maskRefusedQueryResult, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

const STATE = {
  open: { label: "Open", tone: "warn" },
  resolved: { label: "Resolved", tone: "ok" },
  dismissed: { label: "Dismissed", tone: "neutral" },
} satisfies Record<IssueState, { label: string; tone: ChipProps["tone"] }>;
const DATE = "font-mono text-[11px] tabular-nums text-faint";

/** What an issue applies to, for its one summary line. */
function issueScope(issue: ImprovementIssue): string {
  const tasks = issue.tasks.length ? issue.tasks.join(", ") : "Whole run";
  return [issue.where?.replaceAll("_", " "), tasks, issue.configuration].filter(Boolean).join(" · ");
}

/** A date as this reader writes it. */
const day = (value: string) => new Date(value).toLocaleDateString();

/** The analysts' verdicts on one issue that this reader may read. */
function VerdictTrail({ issue }: { issue: ImprovementIssue }) {
  if (!issue.verdicts.length) return null;
  return <details className="rounded-[var(--radius)] bg-elev/30 text-sm">
    <summary className="cursor-pointer px-3 py-2 text-xs font-semibold text-muted">Verdicts ({issue.verdicts.length})</summary>
    <ul className="space-y-2 px-3 pb-2">{issue.verdicts.map((found, index) => <li key={`${found.analysisId}:${index}`}>
      <span className="font-medium">{found.verdict.replaceAll("_", " ")}</span>
      {found.groupId ? <span className="text-muted"> · run {found.groupId.slice(0, 8)}</span> : null}
      {found.configuration ? <span className="text-muted"> · {found.configuration}</span> : null}
      {found.at ? <span className={DATE}> · {day(found.at)}</span> : null}
      <p className="text-muted">{found.evidence}</p>
    </li>)}</ul>
  </details>;
}

/** The form that sets one issue aside; a reason is required, as later analyses read it. */
function DismissForm({ issue, onDone }: { issue: ImprovementIssue; onDone: () => void }) {
  const { identity } = useIdentity();
  const client = useQueryClient();
  const [reason, setReason] = useState("");
  const dismiss = useMutation({
    mutationFn: () => dismissIssue(issue.issueId, reason.trim()),
    onSuccess: async () => { onDone(); await client.invalidateQueries({ queryKey: ["improvement-issues", identity.userId] }); },
  });
  return <form className="space-y-2" onSubmit={(event) => { event.preventDefault(); dismiss.mutate(); }}>
    <label className="block text-sm">Why dismiss this? Later analyses are told not to raise it again without new evidence.
      <textarea aria-label="Reason for dismissing" className="input mt-1 w-full text-sm" value={reason} onChange={(event) => setReason(event.target.value)} />
    </label>
    {dismiss.error ? <p role="alert" className="text-sm text-err">{dismiss.error.message}</p> : null}
    <div className="flex flex-wrap gap-2">
      <Button type="submit" disabled={!reason.trim() || dismiss.isPending}>Dismiss issue</Button>
      <Button type="button" variant="ghost" onClick={onDone}>Cancel</Button>
    </div>
  </form>;
}

/** One issue: its state, the change, where it applies, what was measured and its trail.
 *  *refinable* says this reader can take agent-setup issues into Task QA here. */
function IssueRow({ issue, refinable }: { issue: ImprovementIssue; refinable: boolean }) {
  const [dismissing, setDismissing] = useState(false);
  /** Open Task QA with this issue's reports and trials chosen. */
  function refine() {
    const url = new URL(window.location.href);
    url.searchParams.set("issue", issue.issueId);
    url.searchParams.set("view", "qa");
    replaceUrl(`${url.pathname}${url.search}`);
  }
  const state = STATE[issue.state];
  const mayRefine = refinable && issue.where === "agent_setup" && issue.state !== "dismissed";
  const mayDismiss = issue.mayDismiss && issue.state !== "dismissed";
  return <li className="min-w-0 space-y-2 px-4 py-3 [overflow-wrap:anywhere]">
    <div className="grid grid-cols-1 items-center gap-x-4 gap-y-2 sm:grid-cols-[minmax(0,1fr)_auto]">
      <div className="flex min-w-0 items-center gap-2">
        <Chip tone={state.tone}>{state.label}</Chip>
        <span className="min-w-0 text-xs text-muted">{issueScope(issue)}</span>
      </div>
      {mayRefine || (mayDismiss && !dismissing) ? (
        <div className="flex flex-wrap items-center justify-end gap-1.5">
          {mayRefine ? <Button size="sm" className="h-7" onClick={refine}>Refine in Task QA</Button> : null}
          {mayDismiss && !dismissing ? <Button size="sm" className="h-7" variant="ghost" onClick={() => setDismissing(true)}>Dismiss</Button> : null}
        </div>
      ) : null}
    </div>
    {mayDismiss && dismissing ? <DismissForm issue={issue} onDone={() => setDismissing(false)} /> : null}
    <p className="text-sm">{issue.change}</p>
    {issue.expect ? <p className="text-sm text-muted">Expected: {issue.expect}</p> : null}
    {issue.state === "dismissed" ? <p className="text-sm text-muted">Dismissed: {issue.dismissedReason}</p> : null}
    <p className={DATE}>First seen {day(issue.firstSeenAt)} · last seen {day(issue.lastSeenAt)}{issue.groupId ? ` · raised from run ${issue.groupId.slice(0, 8)}` : ""}</p>
    <MeasuredRows rows={issue.measured} />
    <VerdictTrail issue={issue} />
  </li>;
}

/** One benchmark analysis whose newest report the issues list follows. */
export type IssuesReport = { readonly analysisId?: string; readonly status?: AnalysisStatus };

/** What analyses found on *source*'s benchmark across runs, known to each new analysis.
 *  *reports* (each analysis id and status) moves when one is filed, so its issues appear without a reload. */
export function AnalyzeIssues({ source, reports, canRefine = false }: { source: BenchmarkSource; reports: readonly IssuesReport[]; canRefine?: boolean }) {
  const [expanded, setExpanded] = useState(true);
  const queryClient = useQueryClient();
  useObserveQueryRefusals();
  const { identity } = useIdentity();
  // *canRefine*: this viewer may open Task QA on the benchmark, as its owner or an admin.
  const refinable = canRefine && source.kind === "custom";
  const issuesOptions = issuesQuery(identity.userId, source, reports.map((report) => `${report.analysisId}:${report.status}`).join(), queryClient);
  const listed = maskRefusedQueryResult(queryClient, issuesOptions.queryKey, useQuery(issuesOptions));
  const issues = listed.data ?? [];
  // A report's findings are recorded after it reads ready, a dismissal moves its issue's row, and a deleted report takes its
  // issues: the projection and each of those writes notify the benchmark's one subject, which outlives the raising report.
  useLiveSubjects([liveSubject.benchmarkAnalyses(source.id)], issuesOptions.queryKey);
  if (listed.error) return <p role="alert" className="text-sm text-err">{listed.error.message}</p>;
  if (!issues.length) return null;
  const current = issues.filter((issue) => issue.state !== "dismissed");
  const dismissed = issues.filter((issue) => issue.state === "dismissed");
  const open = current.filter((issue) => issue.state === "open").length;
  const resolved = current.length - open;
  return <section aria-label="Issues" className="surface-card min-h-0 min-w-0 overflow-clip">
    <h3 aria-label={`Issues · ${open} open, ${resolved} resolved`}>
      <button type="button" aria-expanded={expanded}
        className="flex w-full flex-wrap items-center gap-2 bg-elev/65 px-4 py-2.5 text-sm font-semibold text-text hover:bg-elev focus-visible:-outline-offset-2"
        onClick={() => setExpanded(!expanded)}>
        <ChevronDown aria-hidden size={16} className={expanded ? "text-muted" : "-rotate-90 text-muted"} />
        Issues
        <Chip tone={STATE.open.tone} className="ml-auto font-mono tabular-nums">{open} open</Chip>
        <Chip tone={STATE.resolved.tone} className="font-mono tabular-nums">{resolved} resolved</Chip>
      </button>
    </h3>
    {/* On 2026-12-31, 254 open issues pushed the report below the entire list. */}
    <div tabIndex={0} hidden={!expanded} className="max-h-[28rem] overflow-y-auto divide-y divide-border-soft border-t border-border-soft focus-visible:-outline-offset-2">
      <ul className="divide-y divide-border-soft">{current.map((issue) => <IssueRow key={issue.issueId} issue={issue} refinable={refinable} />)}</ul>
      {dismissed.length ? <details>
        <summary className="cursor-pointer bg-elev/30 px-4 py-2.5 text-sm font-medium text-muted">Dismissed ({dismissed.length})</summary>
        <ul className="divide-y divide-border-soft">{dismissed.map((issue) => <IssueRow key={issue.issueId} issue={issue} refinable={refinable} />)}</ul>
      </details> : null}
    </div>
  </section>;
}
