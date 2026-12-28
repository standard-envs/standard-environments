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
import { isOn, LaneHeading } from "./workflow-lane-controls";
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
      detail: parseExactInstant(since) ? (
        <span>Import started <time dateTime={since}>{formatViewerTimestamp(since)}</time></span>
      ) : null,
    };
  }
  if (run.round === null) return { saved, detail: null };
  if (!run.rounds.includes(run.round)) return null;
  const round = records.rounds?.find((item) =>
    item.id === run.round && item.kind === "lane" && item.lane === name && item.run === run.folder
  );
  if (!round) return null;
  const { status } = round;
  if (!isWorking(status) && !isOver(status) && status !== "plan_ready") return { saved, detail: null };
  return {
    saved,
    detail: (
      <>
        {status !== "pr_opening" || linked ? <RoundChip status={status} /> : null}
        {stepTime(round)}
      </>
    ),
  };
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
  const off = records !== null && !isOn(records, name);
  const record = records?.lanes.find((each) => each.name === name);
  const activity = records && record ? runActivity(workflowId, lane, record, records, linked) : null;
  // LaneHeading always shows Grouping when record exists, so keep that as the single Grouping display.
  const overrides = (record?.overrides ?? []).filter((entry) => entry.name !== "group");
  const title = (
    <Link className="min-w-0 break-words text-[13px] font-medium text-accent hover:underline" href={laneHref}>
      {name}
    </Link>
  );
  const serviceSettings =
    owned && serviceOn ? (
      <Link
        className={cn("button-secondary", deleting && "pointer-events-none opacity-40")}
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

  return (
    <li
      aria-label={`${name} lane`}
      className={cn("surface-card px-4 py-3", off && "opacity-60")}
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
            extra={<>{serviceSettings}{deleteMenu}</>}
            disabled={deleting}
          />
          {deleteFeedback}
          {overrides.length > 0 ? (
            <p className="mt-1 break-words font-mono text-[10.5px] text-muted">
              {overrides.map(formatLaneOverride).join(" · ")}
            </p>
          ) : null}
          {lane || activity ? (
            <p className="mt-1 flex flex-wrap items-center gap-2 font-mono text-[10.5px] text-faint">
              <span>
                {lane ? `Stored: ${counted(lane.runs, "run")} · newest ` : null}
                {activity ? <>run saved {activity.saved}</> : lane && formatViewerTimestamp(lane.newest.ended_at ?? lane.newest.started_at)}
              </span>
              {activity?.detail}
            </p>
          ) : null}
        </>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-2">
            {title}
            {runningLabel ? <Chip tone="accent">{runningLabel}</Chip> : null}
            {lane ? (
              <span className="font-mono text-[10.5px] text-faint">
                {counted(lane.runs, "run")} · newest {formatViewerTimestamp(lane.newest.ended_at ?? lane.newest.started_at)}
              </span>
            ) : null}
            {serviceSettings || deleteMenu ? (
              <span className="ml-auto flex flex-wrap items-center gap-2">
                {serviceSettings}
                {deleteMenu}
              </span>
            ) : null}
          </div>
          {deleteFeedback}
        </>
      )}
    </li>
  );
}
