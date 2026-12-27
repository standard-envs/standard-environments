"use client";

import Link from "next/link";
import { useState } from "react";

import { MachineCost } from "@/components/machine-cost";
import { RoundChip, RoundSteps } from "@/components/workflow-round";
import { resolvedTrackerOf, type ReplanAction, type ResolvedTrackerRow, type WorkflowRecords } from "@/data/refinement-client";
import { formatViewerDate, formatViewerTime, formatViewerTimestamp } from "@/lib/utils";

import { workflowRoundHref } from "../workflow-addresses";
import { pressFailure, useReplanPress } from "./workflow-run-actions";

/** Picker state for the visible tracker rows. */
interface Picker {
  offered: ReadonlySet<string>;
  ticked: ReadonlySet<string>;
  tick: (id: string, checked: boolean) => void;
}

/** One selected lane or master round, using the service's saved fields. */
function TrackerRound({ workflowId, row, picker }: { workflowId: string; row: ResolvedTrackerRow; picker?: Picker }) {
  // Hosted tracker times pass through iso_time. Ended-run writers store the save time with instant.
  const { entry, round, runSavedAt } = row;
  let name = round.lane ?? "Round";
  if (round.kind === "master") {
    name = round.group === null ? "Master plan" : `Master of group ${round.group}`;
  }
  const title = <span className="font-medium">{name}</span>;
  return (
    <li className="space-y-1 py-2">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11.5px]">
        {picker?.offered.has(round.id) ? (
          <label className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={picker.ticked.has(round.id)}
              onChange={(event) => picker.tick(round.id, event.target.checked)}
            />
            {title}
          </label>
        ) : title}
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
function TrackerRows({ workflowId, rows, picker }: {
  workflowId: string; rows: readonly ResolvedTrackerRow[]; picker?: Picker;
}) {
  const groups: { day: string; rows: ResolvedTrackerRow[] }[] = [];
  // Review note: the server renders the workflow loading state. This tracker
  // mounts after the browser's detail read, so date groups are formed in the viewer's zone.
  for (const row of rows) {
    const day = row.entry.at === null ? "Undated" : formatViewerDate(row.entry.at);
    const last = groups.at(-1);
    if (last?.day === day) last.rows.push(row);
    else groups.push({ day, rows: [row] });
  }
  return (
    groups.length ? groups.map(({ day, rows }) => (
      <div key={rows[0].round.id}>
        <h3 className="border-b border-border-soft pb-1 font-mono text-[11px] text-muted">{day}</h3>
        <ul aria-label={day} className="divide-y divide-border-soft">
          {rows.map((row) => <TrackerRound key={row.round.id} workflowId={workflowId} row={row} picker={picker} />)}
        </ul>
      </div>
    )) : <p className="font-mono text-[11px] text-muted">No rounds to show.</p>
  );
}

/** The owner's replan controls for the currently displayed group and saved rows. */
function TrackerReplan({ workflowId, userId, group, action, rows }: {
  workflowId: string; userId: string; group: number; action: ReplanAction; rows: readonly ResolvedTrackerRow[];
}) {
  const press = useReplanPress(userId, workflowId);
  const [ticked, setTicked] = useState<ReadonlySet<string>>(() => new Set());
  const ids = new Set(action.roundIds);
  const offered = new Set(rows.filter(({ round }) => ids.has(round.id)).map(({ round }) => round.id));
  const chosen = [...ticked].filter((id) => offered.has(id));
  if (chosen.length < ticked.size) setTicked(new Set(chosen));

  /** Keep the owner's tick order as boxes are added or removed. */
  function tick(id: string, checked: boolean) {
    setTicked((before) => {
      const next = new Set(before);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  /** Submit this group's ticked IDs and remove those IDs when the press succeeds. */
  function submit() {
    const sent = new Set(chosen);
    press.submit(group, chosen, () => setTicked((before) => new Set([...before].filter((id) => !sent.has(id)))));
  }

  return (
    <>
      <div className="space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-[11.5px] text-muted">Group {group}</span>
          <button
            type="button"
            className="button-secondary"
            disabled={press.isPending || !action.enabled || chosen.length === 0}
            onClick={submit}
          >
            {press.isPending ? "Sending…" : action.label}
          </button>
        </div>
        {action.whyNot ? <p className="text-[11px] text-faint">{action.whyNot}</p> : null}
        {press.isError ? <p role="alert" className="text-[11.5px] text-err">{pressFailure(press.error, "workflow")}</p> : null}
        <MachineCost what="Starting a master" />
      </div>
      <TrackerRows workflowId={workflowId} rows={rows} picker={{ offered, ticked, tick }} />
    </>
  );
}

/** The workflow's saved rounds, with the owner picker when the detail offers one. */
export function WorkflowTracker({ workflowId, userId, owned, records }: {
  workflowId: string; userId: string; owned: boolean; records: WorkflowRecords;
}) {
  const rows = resolvedTrackerOf(records);
  if (rows === null) return null;
  const group = records.workflow?.group;
  const action = records.workflow?.replan;
  return (
    <section aria-label="Saved rounds" className="surface-card space-y-2 px-4 py-3">
      <h2 className="font-mono text-[11.5px] font-medium">Saved rounds</h2>
      {owned && group && action && action.roundIds !== null ? (
        <TrackerReplan key={group.number} workflowId={workflowId} userId={userId} group={group.number} action={action} rows={rows} />
      ) : <TrackerRows workflowId={workflowId} rows={rows} />}
    </section>
  );
}
