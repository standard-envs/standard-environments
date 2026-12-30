"use client";

import Link from "next/link";
import { type ReactNode, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { counted } from "@/components/workflow-refinement";
import { BatchChip, reasonText, RoundChip } from "@/components/workflow-round";
import {
  resolvedTrackerOf,
  type RefinementRound,
  type ResolvedTrackerRow,
  type WorkflowRecords,
} from "@/data/refinement-client";
import { repositoryForLane, type TraceFolderDetail } from "@/data/traces-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import { formatViewerDate, formatViewerTime, formatViewerTimestamp } from "@/lib/utils";

import { workflowRoundHref } from "../workflow-addresses";
import { GroupHeader, MasterActions, MasterRowExtras, MasterStatus, type Named } from "./master-plan";

/** Picker state for the visible tracker rows. */
interface Picker {
  offered: ReadonlySet<string>;
  ticked: ReadonlySet<string>;
  tick: (id: string, checked: boolean) => void;
}

/** Whether the round's owning scope (workflow for master, lane for lane) has a linked repository. */
function isRoundLinked(round: RefinementRound, refinement: TraceFolderDetail["refinement"]): boolean {
  if (round.kind === "master") return Boolean(refinement?.repository);
  return Boolean(round.lane && repositoryForLane(refinement, round.lane));
}

/** Display title for one lane or master round. */
function roundName(round: RefinementRound): string {
  if (round.kind === "master") return round.group === null ? "Master plan" : `Master of group ${round.group}`;
  return round.lane ?? "Round";
}

/** Resolve a fallback master round's display timestamp from its plan end or creation time. */
function roundFallbackAt(round: RefinementRound): string | null {
  const iso = round.stages.find((stage) => stage.label === "plan")?.endedAt ?? round.createdAt;
  return iso && Number.isFinite(Date.parse(iso)) ? iso : null;
}

/** Shared compact row body for both day-grouped tracker rows and untracked fallback master rows. */
function RoundRowContent({
  workflowId,
  userId,
  owned,
  round,
  named,
  linked,
  hasReplan,
  picker,
  role,
  at,
  timeFormat,
  runSavedAt,
  prUrl,
}: {
  workflowId: string;
  userId: string;
  owned: boolean;
  round: RefinementRound;
  named: Named;
  linked: boolean;
  hasReplan: boolean;
  picker?: Picker;
  role?: string;
  at: string | null;
  timeFormat: "time" | "timestamp";
  runSavedAt?: string | null;
  prUrl?: string | null;
}) {
  const title = <span className="font-medium">{roundName(round)}</span>;
  return (
    <>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11.5px]">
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
        {role === "earlier" ? <span className="text-muted">Earlier round</span> : null}
        <RoundChip status={round.status} />
        <BatchChip launch={round} />
        {at !== null ? (
          <time className="font-mono text-[10.5px] text-muted" dateTime={at}>
            {timeFormat === "time" ? formatViewerTime(at) : formatViewerTimestamp(at)}
          </time>
        ) : null}
        {runSavedAt ? (
          <span className="font-mono text-[10.5px] text-muted">
            Run saved <time dateTime={runSavedAt}>{formatViewerTimestamp(runSavedAt)}</time>
          </span>
        ) : null}
        <span className="ml-auto flex items-center gap-2 text-[11.5px] text-accent">
          <Link className="underline" prefetch={false} href={workflowRoundHref(workflowId, round.id)}>Open</Link>
          {prUrl ? (
            <a className="underline" href={prUrl} target="_blank" rel="noreferrer">PR</a>
          ) : null}
        </span>
      </div>
      {round.failure ? <p className="text-[11px] text-err"><CreditRefusalText text={reasonText(round.failure, linked)} /></p> : null}
      {round.kind === "master" ? (
        <MasterRowExtras workflowId={workflowId} userId={userId} owned={owned} round={round} named={named} hasReplan={hasReplan} />
      ) : null}
    </>
  );
}

/** One compact lane or master round row inside the day-grouped tracker list. */
function TrackerRound({ workflowId, userId, owned, row, named, refinement, hasReplan, picker }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  row: ResolvedTrackerRow;
  named: Named;
  refinement: TraceFolderDetail["refinement"];
  hasReplan: boolean;
  picker?: Picker;
}) {
  // Hosted tracker times pass through iso_time. Ended-run writers store the save time with instant.
  const { entry, round, runSavedAt } = row;
  return (
    <li className="space-y-1 py-1.5">
      <RoundRowContent
        workflowId={workflowId}
        userId={userId}
        owned={owned}
        round={round}
        named={named}
        linked={isRoundLinked(round, refinement)}
        hasReplan={hasReplan}
        picker={picker}
        role={entry.role}
        at={entry.at}
        timeFormat="time"
        runSavedAt={runSavedAt}
        prUrl={entry.prUrl}
      />
    </li>
  );
}

/** One compact master round not already listed in the tracker rows (older or non-tracker responses). */
function FallbackMasterRow({ workflowId, userId, owned, round, named, linked, hasReplan }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  round: RefinementRound;
  named: Named;
  linked: boolean;
  hasReplan: boolean;
}) {
  return (
    <div className="space-y-1 py-1.5">
      <RoundRowContent
        workflowId={workflowId}
        userId={userId}
        owned={owned}
        round={round}
        named={named}
        linked={linked}
        hasReplan={hasReplan}
        at={roundFallbackAt(round)}
        timeFormat="timestamp"
      />
    </div>
  );
}

/** The service's selected rounds, grouped by consecutive dates in the viewer's time zone. */
function TrackerRows({ workflowId, userId, owned, rows, named, refinement, hasReplan, picker }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  rows: readonly ResolvedTrackerRow[];
  named: Named;
  refinement: TraceFolderDetail["refinement"];
  hasReplan: boolean;
  picker?: Picker;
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
  return groups.map(({ day, rows }) => (
    <div key={rows[0].round.id}>
      <h3 className="border-b border-border-soft pb-0.5 font-mono text-[10.5px] text-muted">{day}</h3>
      <ul aria-label={day} className="divide-y divide-border-soft">
        {rows.map((row) => (
          <TrackerRound
            key={row.round.id}
            workflowId={workflowId}
            userId={userId}
            owned={owned}
            row={row}
            named={named}
            refinement={refinement}
            hasReplan={hasReplan}
            picker={picker}
          />
        ))}
      </ul>
    </div>
  ));
}

/** Group-keyed body so picker selections and legacy chooser state reset whenever the group changes. */
function TrackerCardBody({ workflowId, userId, owned, records, trackerRows, runs, refinement }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  records: WorkflowRecords;
  trackerRows: readonly ResolvedTrackerRow[] | null;
  runs: readonly WorkflowRun[];
  refinement: TraceFolderDetail["refinement"];
}) {
  const [ticked, setTicked] = useState<ReadonlySet<string>>(() => new Set());
  const workflow = records.workflow;
  const group = workflow?.group ?? null;
  const replan = workflow?.replan ?? null;
  const rounds = records.rounds ?? [];
  const workflowLinked = Boolean(refinement?.repository);

  /** The name of a lane's run from the workflow read or loaded runs, else its folder. */
  const named: Named = (lane, folder, runName) =>
    runName ?? runs.find((run) => run.lane === lane && run.folder === folder)?.name ?? folder;

  const useTrackerPicker = Boolean(owned && group && replan && replan.roundIds !== null && trackerRows !== null);
  const offered = useTrackerPicker
    ? new Set((trackerRows ?? []).filter(({ round }) => replan!.roundIds!.includes(round.id)).map(({ round }) => round.id))
    : new Set<string>();
  const chosen = useTrackerPicker ? [...ticked].filter((id) => offered.has(id)) : [];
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

  /** Clear only the round IDs that were sent in a succeeded replan press. */
  function clear(sent: readonly string[]) {
    const removed = new Set(sent);
    setTicked((before) => new Set([...before].filter((id) => !removed.has(id))));
  }

  // Deduplicate masters: feature the newest master overall when absent from trackerRows, and fold remaining untracked masters.
  const shownMasterIds = new Set((trackerRows ?? []).filter((r) => r.round.kind === "master").map((r) => r.round.id));
  const allMasters = rounds
    .filter((round) => round.kind === "master")
    .sort((one, other) => (other.createdAt ?? "").localeCompare(one.createdAt ?? ""));
  const newestMaster = allMasters[0] ?? null;
  const featuredMaster = newestMaster && !shownMasterIds.has(newestMaster.id) ? newestMaster : null;
  const earlierMasters = allMasters.filter(
    (round) => !shownMasterIds.has(round.id) && round.id !== featuredMaster?.id,
  );
  const hasReplan = Boolean(owned && replan);
  let trackerSection: ReactNode = null;
  if (trackerRows !== null && trackerRows.length > 0) {
    trackerSection = (
      <TrackerRows
        workflowId={workflowId}
        userId={userId}
        owned={owned}
        rows={trackerRows}
        named={named}
        refinement={refinement}
        hasReplan={hasReplan}
        picker={useTrackerPicker ? { offered, ticked, tick } : undefined}
      />
    );
  } else if (trackerRows !== null && !featuredMaster) {
    trackerSection = <p className="font-mono text-[11px] text-muted">No rounds to show.</p>;
  }

  return (
    <>
      {group && workflow ? (
        <div className="space-y-0.5">
          <GroupHeader workflowId={workflowId} group={group} lanes={records.lanes} />
          <MasterStatus owned={owned} workflow={workflow} group={group} lanes={records.lanes} rounds={rounds} named={named} />
        </div>
      ) : null}
      {trackerSection}
      {featuredMaster ? (
        <div className="border-t border-border-soft pt-1">
          <FallbackMasterRow
            workflowId={workflowId}
            userId={userId}
            owned={owned}
            round={featuredMaster}
            named={named}
            linked={workflowLinked}
            hasReplan={hasReplan}
          />
        </div>
      ) : null}
      {earlierMasters.length > 0 ? (
        <details className="text-[11px]">
          <summary className="cursor-pointer text-muted">{counted(earlierMasters.length, "earlier master")}</summary>
          <div className="mt-1 divide-y divide-border-soft">
            {earlierMasters.map((round) => (
              <FallbackMasterRow
                key={round.id}
                workflowId={workflowId}
                userId={userId}
                owned={owned}
                round={round}
                named={named}
                linked={workflowLinked}
                hasReplan={hasReplan}
              />
            ))}
          </div>
        </details>
      ) : null}
      {owned && group && workflow ? (
        <MasterActions
          workflowId={workflowId}
          userId={userId}
          workflow={workflow}
          group={group}
          rounds={rounds}
          named={named}
          picker={useTrackerPicker ? { chosen, clear } : undefined}
        />
      ) : null}
    </>
  );
}

/** Unified workflow card combining the gathering master group, saved rounds and master controls. */
export function WorkflowTracker({ workflowId, userId, owned, records, runs, refinement }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  records: WorkflowRecords;
  runs: readonly WorkflowRun[];
  refinement: TraceFolderDetail["refinement"];
}) {
  if (records.rounds === null) return null;
  const trackerRows = resolvedTrackerOf(records);
  const group = records.workflow?.group ?? null;
  if (trackerRows === null && group === null) return null;
  return (
    <section aria-label="Master & rounds" className="surface-card space-y-2.5 px-4 py-3">
      <h2 className="font-mono text-[11.5px] font-medium">Master &amp; rounds</h2>
      <TrackerCardBody
        key={group?.number ?? "none"}
        workflowId={workflowId}
        userId={userId}
        owned={owned}
        records={records}
        trackerRows={trackerRows}
        runs={runs}
        refinement={refinement}
      />
    </section>
  );
}
