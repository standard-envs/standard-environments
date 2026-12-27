import Link from "next/link";

import { RoundChip, RoundSteps } from "@/components/workflow-round";
import { resolvedTrackerOf, type ResolvedTrackerRow, type WorkflowRecords } from "@/data/refinement-client";
import { formatViewerDate, formatViewerTime, formatViewerTimestamp } from "@/lib/utils";

import { workflowRoundHref } from "../workflow-addresses";

/** One selected lane or master round, using the service's saved fields. */
function TrackerRound({ workflowId, row }: { workflowId: string; row: ResolvedTrackerRow }) {
  const { entry, round, runSavedAt } = row;
  const name = round.kind === "master"
    ? (round.group === null ? "Master plan" : `Master of group ${round.group}`)
    : (round.lane ?? "Round");
  return (
    <li className="space-y-1 py-2">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11.5px]">
        <span className="font-medium">{name}</span>
        {entry.role === "earlier" ? <span className="text-muted">Earlier round</span> : null}
        <RoundChip status={round.status} />
        {entry.phase !== null ? <span className="text-muted">Phase {entry.phase}</span> : null}
        {entry.at !== null ? <time className="font-mono text-muted" dateTime={entry.at}>{formatViewerTime(entry.at)}</time> : null}
      </div>
      {runSavedAt !== null ? (
        <p className="font-mono text-[10.5px] text-muted">
          Run saved <time dateTime={runSavedAt}>{formatViewerTimestamp(runSavedAt)}</time>
        </p>
      ) : null}
      {round.stages.length > 0 ? <RoundSteps stages={round.stages} /> : null}
      {round.failure ? <p className="text-[11.5px] text-err">{round.failure.summary}</p> : null}
      <div className="flex flex-wrap gap-x-3 text-[11.5px] text-accent">
        <Link className="underline" prefetch={false} href={workflowRoundHref(workflowId, round.id)}>Open the plan</Link>
        {entry.prUrl ? (
          <a className="underline" href={entry.prUrl} target="_blank" rel="noreferrer">Open the pull request</a>
        ) : null}
      </div>
    </li>
  );
}

/** The service's selected rounds, grouped by consecutive dates in the viewer's time zone. */
export function WorkflowTracker({ workflowId, records }: { workflowId: string; records: WorkflowRecords }) {
  const selected = resolvedTrackerOf(records);
  if (selected === null) return null;
  const groups: { day: string; rows: ResolvedTrackerRow[] }[] = [];
  // Review note: the server renders the workflow loading state. This tracker
  // mounts after the browser's detail read, so date groups are formed in the viewer's zone.
  for (const row of selected) {
    const day = row.entry.at === null ? "Undated" : formatViewerDate(row.entry.at);
    const last = groups.at(-1);
    if (last?.day === day) last.rows.push(row);
    else groups.push({ day, rows: [row] });
  }
  return (
    <section aria-label="Saved rounds" className="surface-card space-y-2 px-4 py-3">
      <h2 className="font-mono text-[11.5px] font-medium">Saved rounds</h2>
      {groups.length ? groups.map(({ day, rows }) => (
        <div key={rows[0].round.id}>
          <h3 className="border-b border-border-soft pb-1 font-mono text-[11px] text-muted">{day}</h3>
          <ul aria-label={day} className="divide-y divide-border-soft">
            {rows.map((row) => <TrackerRound key={row.round.id} workflowId={workflowId} row={row} />)}
          </ul>
        </div>
      )) : <p className="font-mono text-[11px] text-muted">No rounds to show.</p>}
    </section>
  );
}
