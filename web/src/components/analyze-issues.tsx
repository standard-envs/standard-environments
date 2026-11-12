"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { MeasuredRows } from "@/components/measured-verdicts";
import { Button } from "@/components/ui/button";
import type { AnalysisStatus } from "@/data/analyses-client";
import { dismissIssue, issuesQuery, type ImprovementIssue, type IssueState } from "@/data/improvement-issues";
import type { BenchmarkSource } from "@/data/run-groups-client";
import { TASK_QA_PLUGIN } from "@/components/task-qa/types";
import { useChatAccess } from "@/data/chat-access";
import { useIdentity } from "@/lib/identity";
import { replaceUrl } from "@/lib/url-view";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useZeroImprovementIssues, type ZeroImprovementIssue } from "@/lib/zero-reads";

/** Rows the replica keeps live, as `improvementIssues.viewport` takes at most. */
const LIVE_ROWS = 100;
const STATE_LABEL: Record<IssueState, string> = { open: "Open", resolved: "Resolved", dismissed: "Dismissed" };

/** The REST rows with what the replica says now, so a verdict or a dismissal shows at once. */
function withLiveState(issues: readonly ImprovementIssue[], live: readonly ZeroImprovementIssue[]): ImprovementIssue[] {
  const rows = new Map(live.map((row) => [row.issueId, row]));
  return issues.map((issue) => {
    const row = rows.get(issue.issueId);
    return row ? { ...issue, state: row.state as IssueState, dismissedReason: row.dismissedReason ?? issue.dismissedReason } : issue;
  });
}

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
  return <details className="text-sm">
    <summary>Verdicts ({issue.verdicts.length})</summary>
    <ul className="mt-1 space-y-1">{issue.verdicts.map((found, index) => <li key={`${found.analysisId}:${index}`}>
      <span className="font-medium">{found.verdict.replaceAll("_", " ")}</span>
      {found.groupId ? <span className="text-muted"> · run {found.groupId.slice(0, 8)}</span> : null}
      {found.configuration ? <span className="text-muted"> · {found.configuration}</span> : null}
      {found.at ? <span className="text-muted"> · {day(found.at)}</span> : null}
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
      <textarea aria-label="Reason for dismissing" className="mt-1 w-full rounded border border-border-soft bg-panel px-3 py-2 text-sm" value={reason} onChange={(event) => setReason(event.target.value)} />
    </label>
    {dismiss.error ? <p role="alert">{dismiss.error.message}</p> : null}
    <div className="flex gap-2">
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
  return <li className="space-y-1 rounded border border-border-soft p-3">
    <div className="flex flex-wrap items-baseline gap-2">
      <span className="text-xs font-medium uppercase text-muted">{STATE_LABEL[issue.state]}</span>
      <span className="text-sm text-muted">{issueScope(issue)}</span>
    </div>
    <p className="text-sm">{issue.change}</p>
    {issue.expect ? <p className="text-sm text-muted">Expected: {issue.expect}</p> : null}
    {issue.state === "dismissed" ? <p className="text-sm text-muted">Dismissed: {issue.dismissedReason}</p> : null}
    <p className="text-xs text-muted">First seen {day(issue.firstSeenAt)} · last seen {day(issue.lastSeenAt)}{issue.groupId ? ` · raised from run ${issue.groupId.slice(0, 8)}` : ""}</p>
    <MeasuredRows rows={issue.measured} />
    <VerdictTrail issue={issue} />
    {refinable && issue.where === "agent_setup" && issue.state !== "dismissed" ? <Button variant="ghost" onClick={refine}>Refine in Task QA</Button> : null}
    {issue.mayDismiss && issue.state !== "dismissed"
      ? dismissing ? <DismissForm issue={issue} onDone={() => setDismissing(false)} /> : <Button variant="ghost" onClick={() => setDismissing(true)}>Dismiss</Button>
      : null}
  </li>;
}

/** One benchmark analysis whose newest report the issues list follows. */
export type IssuesReport = { readonly analysisId?: string; readonly status?: AnalysisStatus };

/** What analyses found on *source*'s benchmark across runs, known to each new analysis.
 *  *reports* (each analysis id and status) moves when one is filed, so its issues appear without a reload. */
export function AnalyzeIssues({ source, reports }: { source: BenchmarkSource; reports: readonly IssuesReport[] }) {
  const { identity } = useIdentity();
  // Task QA's launch switch decides who is offered a refinement, not the reader's role.
  const refinable = useChatAccess(TASK_QA_PLUGIN).shown && source.kind === "custom";
  const issuesOptions = issuesQuery(identity.userId, source, reports.map((report) => `${report.analysisId}:${report.status}`).join());
  const listed = useQuery(issuesOptions);
  // A report's findings are recorded after it reads ready, and that write notifies its `analysis:` subject.
  useLiveSubjects(reports.map((report) => liveSubject.analysis(report.analysisId)), issuesOptions.queryKey);
  const ids = useMemo(() => (listed.data ?? []).slice(0, LIVE_ROWS).map((issue) => issue.issueId), [listed.data]);
  const live = useZeroImprovementIssues(ids, ids.length > 0);
  const issues = useMemo(() => withLiveState(listed.data ?? [], Array.isArray(live) ? live : []), [listed.data, live]);
  const ahead = issues.filter((issue, index) => issue.state !== listed.data?.[index]?.state).map((issue) => `${issue.issueId}:${issue.state}`).join();
  const { refetch } = listed;
  useEffect(() => {
    // Zero carries the state alone; a verdict's numbers come with the list.
    // Review note (PR 1368): a regrade that leaves the state as it was shows on the next
    // read. Nothing polls per issue (Code rule 10), and verdict rows are not on Zero.
    if (ahead) void refetch();
  }, [ahead, refetch]);
  if (listed.error) return <p role="alert">{listed.error.message}</p>;
  if (!issues.length) return null;
  const current = issues.filter((issue) => issue.state !== "dismissed");
  const dismissed = issues.filter((issue) => issue.state === "dismissed");
  const open = current.filter((issue) => issue.state === "open").length;
  return <section aria-label="Issues" className="space-y-2">
    <h3 className="text-sm font-medium">Issues · {open} open, {current.length - open} resolved</h3>
    <ul className="space-y-2">{current.map((issue) => <IssueRow key={issue.issueId} issue={issue} refinable={refinable} />)}</ul>
    {dismissed.length ? <details>
      <summary className="text-sm">Dismissed ({dismissed.length})</summary>
      <ul className="mt-2 space-y-2">{dismissed.map((issue) => <IssueRow key={issue.issueId} issue={issue} refinable={refinable} />)}</ul>
    </details> : null}
  </section>;
}
