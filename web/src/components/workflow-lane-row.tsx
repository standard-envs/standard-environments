"use client";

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
  type RefinementLane,
  type RefinementLaneOverride,
  type RefinementRound,
  type WorkflowRecords,
} from "@/data/refinement-client";
import type { WorkflowLane } from "@/data/workflow-runs-client";
import { cn, formatViewerTimestamp } from "@/lib/utils";

import { WorkflowLaneDeleteMenu, useWorkflowLaneDeletion } from "./workflow-lane-delete";
import { LaneHeading } from "./workflow-lane-controls";
import { counted } from "./workflow-refinement";
import { RoundChip } from "./workflow-round";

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
      status: "importing",
      detail: parseExactInstant(since) ? (
        <span>Import started <time dateTime={since}>{formatViewerTimestamp(since)}</time></span>
      ) : null,
    };
  }
  if (run.round === null) return { saved, detail: null, status: null };
  if (!run.rounds.includes(run.round)) return null;
  const round = records.rounds?.find((item) =>
    item.id === run.round && item.kind === "lane" && item.lane === name && item.run === run.folder
  );
  if (!round) return null;
  const { status } = round;
  if (!isWorking(status) && !isOver(status) && status !== "plan_ready") return { saved, detail: null, status: null };
  return {
    saved,
    status,
    detail: (
      <>
        {status !== "pr_opening" || linked ? <RoundChip status={status} /> : null}
        {stepTime(round)}
      </>
    ),
  };
}

/** Map lane activity and a matching selected round to an accessible mark. */
function laneMark(record: RefinementLane | undefined, status: string | null | undefined, newestRunning: boolean) {
  let symbol = "○";
  let words = "Waiting";
  let color = "text-muted";
  if (!record) {
    words = "Refinement status unknown";
    if (newestRunning) { symbol = "●"; words = "Newest run is running"; color = "text-accent"; }
  } else if (!record.on) {
    words = "Off";
  } else if (status === "importing" || (status && isWorking(status))) {
    symbol = "●"; words = "Working"; color = "text-accent";
  } else if (status?.endsWith("_failed")) {
    symbol = "✕"; words = "Failed"; color = "text-err";
  } else if (status && ["plan_ready", "plan_in_master", "built", "pr_opened"].includes(status)) {
    symbol = "✓"; words = "Done"; color = "text-ok";
  } else if (!status && ["working", "importing"].includes(record.status)) {
    symbol = "●"; words = "Working"; color = "text-accent";
  } else if (!status && record.status === "failed") {
    symbol = "✕"; words = "Failed"; color = "text-err";
  } else if (!status && record.status === "done") {
    // Review finding (show ✓ here) shown invalid: the service also says done for an unpublished round or a run marked by hand.
    words = "Result unconfirmed";
  }
  return <span role="img" aria-label={words} className={color}>{symbol}</span>;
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
}) {
  const deletion = useWorkflowLaneDeletion(userId, workflowId, name);
  const deleting = deletion.deleting;
  const laneHref = workflowLaneHref(workflowId, name);
  const newestRunning = lane !== undefined && lane.newest.ended_at === null;
  const runningLabel = newestRunning ? "newest running" : undefined;
  const record = records?.lanes.find((each) => each.name === name);
  const activity = records && record ? runActivity(workflowId, lane, record, records, linked) : null;
  // LaneHeading always shows Grouping when record exists, so keep that as the single Grouping display.
  const overrides = (record?.overrides ?? []).filter((entry) => entry.name !== "group");
  const title = (
    <Link className="min-w-0 break-words text-sm font-semibold text-accent hover:underline" href={laneHref}>
      {name}
    </Link>
  );
  const serviceSettings =
    owned && serviceOn ? (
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
  const deleteMenu = owned ? (
    <WorkflowLaneDeleteMenu deletion={deletion} name={name} serviceOn={serviceOn} part="menu" />
  ) : null;
  const deleteFeedback = owned ? (
    <WorkflowLaneDeleteMenu deletion={deletion} name={name} serviceOn={serviceOn} part="feedback" />
  ) : null;

  const marker = laneMark(record, activity?.status, newestRunning);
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
            marker={marker}
            details={details}
            hideStatus={activity?.status === "not_published"}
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
                {marker}{title}
                {runningLabel ? <Chip tone="accent">{runningLabel}</Chip> : null}
              </div>
              {details}
            </div>
            {serviceSettings || deleteMenu ? (
              <span className="flex flex-wrap items-center gap-2 self-start">
                {serviceSettings}
                {deleteMenu ? <span className="[&>span>button]:h-8">{deleteMenu}</span> : null}
              </span>
            ) : null}
          </div>
          {deleteFeedback}
        </>
      )}
    </li>
  );
}
