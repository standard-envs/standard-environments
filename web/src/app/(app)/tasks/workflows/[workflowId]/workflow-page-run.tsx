import Link from "next/link";

import { Chip } from "@/components/ui/chip";
import { formatDayTime } from "@/components/workflow-crumbs";
import { LANE_CHIPS } from "@/components/workflow-lane-controls";
import { OffRunControls } from "@/components/workflow-off-state";
import { counted } from "@/components/workflow-refinement";
import { reasonText, RoundChip, WorkflowRound } from "@/components/workflow-round";
import { EndRun } from "@/components/workflow-runs";
import type { RefinementOutcomes, RefinementRound, RefinementRun, WorkflowRecords } from "@/data/refinement-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import { formatRelative } from "@/lib/utils";

import { workflowRoundHref, workflowRunHref } from "../workflow-addresses";
import { RetryBuild, RunActions } from "./workflow-run-actions";

/** The local dashboard's words for each graded event: one, many, and its column by seat. */
const GRADES = [
  ["outcome", "PR merged", "PRs merged", "PRs merged"],
  ["round", "review round recorded", "review rounds recorded", "Review rounds"],
  ["finding", "finding", "findings", "Findings"],
  ["reopen", "reopen", "reopens", "Reopens"],
  ["regression", "regression", "regressions", "Regressions"],
  ["mistake", "mistake caught", "mistakes caught", "Mistakes"],
  ["wrong", "call struck", "calls struck", "Calls struck"],
] as const;

/** One run row on level 3: time, status, link to level 4, trace files, End run, and service or off-state controls. */
export function WorkflowPageRun({ run, records, owned, userId, linked, serviceOff = false }: {
  run: WorkflowRun;
  records: WorkflowRecords | null;
  owned: boolean;
  userId: string;
  /** Whether the workflow has a linked repository. */
  linked: boolean;
  /** True when the workflow has no refinement service configured. */
  serviceOff?: boolean;
}) {
  const record = records?.runs?.find((each) => each.lane === run.lane && each.folder === run.folder);
  const lane = records?.lanes.find((each) => each.name === run.lane);
  // A workflow the service holds nothing of says so once, above; its runs then say nothing.
  const unsent =
    run.ended_at !== null &&
    !record &&
    records !== null &&
    (records.workflow !== null || records.lanes.length > 0);
  const rounds = (records?.rounds ?? []).filter((round) => record?.rounds.includes(round.id));
  const newest = rounds.find((round) => round.id === record?.round);
  const earlier = rounds
    .filter((round) => round !== newest)
    .sort((a, b) => (b.createdAt ?? "").localeCompare(a.createdAt ?? ""));
  // One stored TraceSession (lead or helper) is streamed as one ATIF trace file (STA-1612 ruling 2).
  const traceFiles = record && record.traceFiles > 0 ? record.traceFiles : run.session_count;
  /** The owner's button on one round, where the round's record offers it. */
  const retry = (round: RefinementRound) =>
    owned ? <RetryBuild userId={userId} workflowId={run.workflow_id} round={round} /> : null;
  return (
    <li aria-label={run.name} className="space-y-1.5 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-[11.5px] font-medium text-text">
          {formatDayTime(run.ended_at ?? run.started_at)}
        </span>
        {run.ended_at === null ? <Chip tone="accent">running</Chip> : null}
        {record ? <RunStatus record={record} round={newest} laneOff={lane?.on === false} /> : null}
        {record && lane?.nextRun === run.folder ? <Chip>Next to refine</Chip> : null}
        <span className="ml-auto flex flex-wrap items-center gap-2">
          {owned && run.ended_at === null ? (
            <EndRun workflowId={run.workflow_id} lane={run.lane} name={run.name} />
          ) : null}
          {serviceOff ? <OffRunControls owned={owned} /> : null}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-1.5 text-[12px]">
        <Link
          className="min-w-0 break-words font-medium text-accent hover:underline"
          href={workflowRunHref(run.workflow_id, run.run_id)}
        >
          {run.name}
        </Link>
        <span className="font-mono text-[10.5px] text-faint">
          · {counted(traceFiles, "trace file")}
        </span>
      </div>
      {unsent ? <p className="text-[11px] text-muted">Trace to Skill has no report from the workflow that this run ended.</p> : null}
      {record?.waiting ? <p className="text-[11px] text-muted">{reasonText(record.waiting, linked)}</p> : null}
      {record?.board ? <p className="text-[11px] text-err">{record.board}</p> : null}
      {record?.outcomes ? <Grades outcomes={record.outcomes} /> : null}
      {newest ? <WorkflowRound round={newest} linked={linked}><PlanLink workflowId={run.workflow_id} round={newest} />{retry(newest)}</WorkflowRound> : null}
      {earlier.length > 0 ? (
        <details className="text-[11px]">
          <summary className="cursor-pointer text-muted">{counted(earlier.length, "earlier round")}</summary>
          <div className="mt-1 space-y-2">
            {earlier.map((round) => (
              <WorkflowRound key={round.id} round={round} linked={linked} withStatus>
                <PlanLink workflowId={run.workflow_id} round={round} />
                {retry(round)}
              </WorkflowRound>
            ))}
          </div>
        </details>
      ) : null}
      {/* Without records the page can't say what a press would do, so it offers none. */}
      {owned && records && run.ended_at !== null ? (
        <RunActions userId={userId} run={run} record={record} />
      ) : null}
    </li>
  );
}

/** The way to a round's plan, once its planner has started. */
function PlanLink({ workflowId, round }: { workflowId: string; round: RefinementRound }) {
  // The service calls the step waiting until a planner starts.
  const step = round.stages.find((stage) => stage.label === "plan");
  if (!step || step.status === "waiting") return null;
  return (
    <div>
      <Link className="button-secondary" href={workflowRoundHref(workflowId, round.id)}>Open the plan</Link>
    </div>
  );
}

/** Where the run stands, in the service's order: importing, then its round, then why it has none. */
function RunStatus({ record, round, laneOff }: { record: RefinementRun; round?: RefinementRound; laneOff: boolean }) {
  if (record.importingSince) {
    return (
      <>
        <Chip tone="accent">Importing the run&apos;s traces</Chip>
        <span className="font-mono text-[10.5px] text-faint">since {formatRelative(record.importingSince)}</span>
      </>
    );
  }
  // A run and its rounds come in one document, so this is never a round still to be read.
  if (record.round) return round ? <RoundChip status={round.status} /> : null;
  if (record.refinedBy === "start") return <Chip>Skipped: from before the lane was set up</Chip>;
  if (record.refinedBy === "user") {
    return (
      <>
        <Chip>Marked done</Chip>
        {record.refinedAt ? (
          <span className="font-mono text-[10.5px] text-faint">{formatRelative(record.refinedAt)}</span>
        ) : null}
      </>
    );
  }
  if (!record.finished) return <Chip>{LANE_CHIPS.saving[0]}</Chip>;
  return <Chip>{laneOff ? "Lane off" : LANE_CHIPS.waiting[0]}</Chip>;
}

/** A run's graded events in one line, opening to a table by seat; nothing where there is none. */
function Grades({ outcomes }: { outcomes: RefinementOutcomes }) {
  const counts = GRADES.flatMap(([op, one, many]) => {
    const count = outcomes.counts[op];
    return count ? [`${count} ${count === 1 ? one : many}`] : [];
  });
  if (counts.length === 0) return null;
  const [merged, ...others] = GRADES;
  return (
    <details className="text-[11px]">
      <summary className="cursor-pointer text-muted">{counts.join(" · ")}</summary>
      <div className="overflow-x-auto">
        <table className="mt-1 whitespace-nowrap text-left [&_td]:pr-3 [&_th]:pr-3 [&_th]:font-medium">
          <thead>
            <tr>
              <th>Seat</th>
              <th>Model</th>
              <th>{merged[3]}</th>
              <th>Rounds on them</th>
              {others.map(([op, , , column]) => <th key={op}>{column}</th>)}
            </tr>
          </thead>
          <tbody className="text-muted">
            {outcomes.seats.map((seat) => (
              <tr key={seat.seat}>
                <td>{seat.seat}</td>
                <td>{seat.models.join(", ") || "—"}</td>
                <td>{seat[merged[0]]}</td>
                <td>{seat.pr_rounds}</td>
                {others.map(([op]) => <td key={op}>{seat[op]}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}
