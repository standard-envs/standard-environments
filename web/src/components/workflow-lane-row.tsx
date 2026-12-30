"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";

import { matchesLaneOrdering, parseExactInstant, sameInstant } from "@/app/(app)/tasks/workflows/[workflowId]/workflow-lane-order";
import {
  workflowLaneHref,
  workflowSettingsHref,
} from "@/app/(app)/tasks/workflows/workflow-addresses";
import { Chip } from "@/components/ui/chip";
import {
  isOver,
  isWorking,
  refinementKeys,
  saveStagedSetting,
  type RefinementLane,
  type RefinementLaneOverride,
  type RefinementRound,
  type WorkflowRecords,
} from "@/data/refinement-client";
import type { WorkflowLane } from "@/data/workflow-runs-client";
import { cn, formatViewerTimestamp } from "@/lib/utils";
import { recordWriteRefusal } from "@/lib/zero-revocation-gate";

import { WorkflowLaneDeleteMenu, useWorkflowLaneDeletion } from "./workflow-lane-delete";
import { GROUPING, LANE_CHIPS, LaneHeading } from "./workflow-lane-controls";
import { counted, refusalOf } from "./workflow-refinement";
import { BatchChip, RoundChip, roundState, STATE_MARKS } from "./workflow-round";

/** Format one explicit lane setting override with its label and safe value, omitting withheld null. */
function formatLaneOverride(entry: RefinementLaneOverride): string {
  return entry.value === null ? entry.label : `${entry.label}: ${entry.value}`;
}

/** Show a recorded build time, or a plan time when the build is a placeholder. */
function stepTime(round: RefinementRound) {
  const build = round.stages.find((stage) => stage.label === "build");
  const step = build?.status === "waiting" || build?.status === "skipped"
    ? round.stages.find((stage) => stage.label === "plan")
    : build;
  if (!step || !["running", "done", "failed"].includes(step.status)) return null;
  const at = step.endedAt ?? step.startedAt;
  if (!at || !parseExactInstant(at)) return null;
  return (
    <span>
      {step.label === "build" ? "Build" : "Plan"} {step.endedAt ? "ended" : "started"}{" "}
      <time dateTime={at}>{formatViewerTimestamp(at)}</time>
    </span>
  );
}

/** Resolve the selected save and its current lane round within the workflow's authorized detail. */
function runActivity(
  workflowId: string,
  lane: WorkflowLane | undefined,
  record: RefinementLane,
  records: WorkflowRecords,
  linked: boolean,
) {
  const { ordering, name } = record;
  if (!record.on || !ordering?.run || !ordering.runId || !ordering.savedAt) return null;
  if (lane && (lane.name !== name || !matchesLaneOrdering(workflowId, lane, ordering))) return null;
  const run = records.runs?.find((item) => item.lane === name && item.folder === ordering.run);
  if (!run?.savedAt || !sameInstant(run.savedAt, ordering.savedAt)) return null;

  const saved = <time dateTime={run.savedAt}>{formatViewerTimestamp(run.savedAt)}</time>;
  if (run.importingSince !== null) {
    const since = run.importingSince;
    return {
      saved,
      launch: run,
      status: null,
      detail: parseExactInstant(since) ? (
        <span>Import started <time dateTime={since}>{formatViewerTimestamp(since)}</time></span>
      ) : null,
    };
  }
  if (run.round === null) return { saved, launch: run, status: null, detail: null };
  if (!run.rounds.includes(run.round)) return null;
  const round = records.rounds?.find((item) =>
    item.id === run.round && item.kind === "lane" && item.lane === name && item.run === run.folder
  );
  if (!round) return null;
  const { status } = round;
  if (!isWorking(status) && !isOver(status) && status !== "plan_ready") return { saved, launch: run, status: null, detail: null };
  return {
    saved,
    launch: run.launchPhase ? run : round,
    status,
    detail: (
      <>
        {status !== "pr_opening" || linked ? <RoundChip status={status} /> : null}
        {stepTime(round)}
      </>
    ),
  };
}

const UNKNOWN = "Refinement status unknown";

/** A circle for a lane with no confirmed result, named *label*. */
function openMark(label: string) {
  return { glyph: STATE_MARKS.waiting.glyph, label, color: "text-muted" };
}

/** A lane's mark: from *roundStatus*, its matched round's, else from the lane's own chip. */
function laneMark(records: WorkflowRecords | null, record: RefinementLane | undefined, roundStatus: string | null | undefined) {
  if (!records) return openMark(UNKNOWN);
  if (!record?.on) return openMark("Off");
  if (roundStatus) return STATE_MARKS[roundState(roundStatus)];
  // The service also says done for an unpublished round and a run marked by hand, so this is no tick.
  if (record.status === "done") return openMark("Result unconfirmed");
  const chip = LANE_CHIPS[record.status];
  if (!chip) return openMark(UNKNOWN);
  const [label, tone] = chip;
  const mark = Object.values(STATE_MARKS).find((each) => each.tone === tone);
  return mark ? { ...mark, label } : openMark(label);
}

/** What the lane marks mean, in one line above the rows. */
export function LaneLegend() {
  const { done, working, failed, waiting } = STATE_MARKS;
  return (
    <p className="text-xs leading-snug text-muted">
      <span className={done.color}>{done.glyph}</span> done · <span className={working.color}>{working.glyph}</span> working ·{" "}
      <span className={failed.color}>{failed.glyph}</span> failed · {waiting.glyph} waiting, off or unknown
    </p>
  );
}

/** Pre-activation Grouping selector for an owned lane row, saving staged `group` for *name*. */
function useStagedLaneGrouping(workflowId: string, userId: string, name: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (value: string) => saveStagedSetting(workflowId, "group", value, name),
    onError: (error) => {
      if (error instanceof Error) recordWriteRefusal(client, refinementKeys.stagedSettingsAll(userId, workflowId), error);
    },
    onSuccess: () => client.invalidateQueries({ queryKey: refinementKeys.stagedSettings(userId, workflowId) }),
  });
}

/** One lane row on level 2 linking to level 3; uses service records when present and app counts otherwise. */
export function WorkflowLaneRow({
  workflowId,
  userId,
  name,
  lane,
  records,
  owned,
  linked,
  serviceOn,
  stagedGrouping,
}: {
  readonly workflowId: string;
  readonly userId: string;
  readonly name: string;
  /** Present for lanes with app runs; undefined for service-only lanes with no runs yet. */
  readonly lane?: WorkflowLane;
  readonly records: WorkflowRecords | null;
  readonly owned: boolean;
  readonly linked: boolean;
  /** Whether the workflow has the refinement service configured. */
  readonly serviceOn: boolean;
  /** Effective staged grouping choice (`on` | `review` | `off`) for owned rows while off. */
  readonly stagedGrouping?: string;
}) {
  const deletion = useWorkflowLaneDeletion(userId, workflowId, name);
  const stagedGroupSave = useStagedLaneGrouping(workflowId, userId, name);
  const deleting = deletion.deleting;
  const laneHref = workflowLaneHref(workflowId, name);
  const newestRunning = lane !== undefined && lane.newest.ended_at === null;
  const runningLabel = newestRunning ? "newest running" : undefined;
  const record = records?.lanes.find((each) => each.name === name);
  const activity = records && record ? runActivity(workflowId, lane, record, records, linked) : null;
  // LaneHeading always shows Grouping when record exists, so keep that as the single Grouping display.
  const overrides = (record?.overrides ?? []).filter((entry) => entry.name !== "group");
  const mark = laneMark(records, record, activity?.status);
  const roundWaits = activity?.status ? roundState(activity.status) === "waiting" : false;
  const title = (
    <>
      <span role="img" aria-label={mark.label} className={cn("text-sm", mark.color)}>{mark.glyph}</span>
      <Link className="min-w-0 break-words text-sm font-semibold text-accent hover:underline" href={laneHref}>
        {name}
      </Link>
    </>
  );
  const serviceSettings = owned ? (
    <Link
      className={cn("button-secondary h-8", deleting && "pointer-events-none opacity-40")}
      href={workflowSettingsHref(workflowId, name)}
      aria-label={`${name} settings`}
      aria-disabled={deleting || undefined}
      tabIndex={deleting ? -1 : undefined}
      onClick={(event) => {
        if (deleting) event.preventDefault();
      }}
    >
      Settings
    </Link>
  ) : null;
  const stagedGroupChoices = stagedGrouping !== undefined ? [...new Set(["on", "review", "off", stagedGrouping])] : [];
  const stagedGroupingControl = owned && !serviceOn && stagedGrouping !== undefined ? (
    <>
      <select
        className="input h-8 w-auto text-[12px]"
        aria-label="Grouping"
        value={stagedGrouping}
        disabled={deleting || stagedGroupSave.isPending}
        onChange={(event) => stagedGroupSave.mutate(event.target.value)}
      >
        {stagedGroupChoices.map((choice) => (
          <option key={choice} value={choice}>{GROUPING[choice] ?? choice}</option>
        ))}
      </select>
      {stagedGroupSave.isPending ? <span className="text-[12px] text-muted">Saving…</span> : null}
    </>
  ) : null;
  const stagedGroupingError = owned && !serviceOn && stagedGroupSave.isError ? (
    <p role="alert" className="mt-1 text-[11.5px] text-err">{refusalOf(stagedGroupSave.error)}</p>
  ) : null;
  const deleteMenu = owned ? (
    <WorkflowLaneDeleteMenu deletion={deletion} name={name} serviceOn={serviceOn} part="menu" />
  ) : null;
  const deleteFeedback = owned ? (
    <WorkflowLaneDeleteMenu deletion={deletion} name={name} serviceOn={serviceOn} part="feedback" />
  ) : null;

  const Activity = records ? "p" : "div";
  const prefix = records ? "Stored: " : "";
  const details = (
    <>
      {lane || activity ? (
        <Activity className="flex flex-wrap items-center gap-2 text-xs leading-snug text-muted">
          <span>
            {lane ? `${prefix}${counted(lane.runs, "run")} · newest ` : null}
            {activity ? <>run saved {activity.saved}</> : lane && formatViewerTimestamp(lane.newest.ended_at ?? lane.newest.started_at)}
          </span>
          {activity?.detail}
          {activity ? <BatchChip launch={activity.launch} /> : null}
        </Activity>
      ) : null}
      {overrides.length > 0 ? (
        <p className="break-words text-xs leading-snug text-muted">
          <span>Own settings: </span>{overrides.map(formatLaneOverride).join(" · ")}
        </p>
      ) : null}
    </>
  );
  return (
    <li
      aria-label={`${name} lane`}
      className="rounded-[var(--radius)] border border-border-soft bg-panel px-3.5 py-2.5"
    >
      {records ? (
        <>
          <LaneHeading
            workflowId={workflowId}
            userId={userId}
            name={name}
            runs={lane ? [lane.newest] : []}
            records={records}
            owned={owned}
            linked={linked}
            title={title}
            runningLabel={runningLabel}
            extra={serviceSettings}
            trailing={deleteMenu ? <span className="[&>span>button]:h-8">{deleteMenu}</span> : null}
            details={details}
            hideStatus={record?.status === "done" && roundWaits}
            compact
            disabled={deleting}
          />
          {deleteFeedback}
        </>
      ) : (
        <>
          <div className="grid gap-x-4 gap-y-2 sm:grid-cols-[minmax(0,1fr)_auto]">
            <div className="min-w-0 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                {title}
                {runningLabel ? <Chip tone="accent">{runningLabel}</Chip> : null}
              </div>
              {details}
            </div>
            {serviceSettings || stagedGroupingControl || deleteMenu ? (
              <span className="flex flex-wrap items-center gap-2 self-start">
                {serviceSettings}
                {stagedGroupingControl}
                {deleteMenu ? <span className="[&>span>button]:h-8">{deleteMenu}</span> : null}
              </span>
            ) : null}
          </div>
          {stagedGroupingError}
          {deleteFeedback}
        </>
      )}
    </li>
  );
}
