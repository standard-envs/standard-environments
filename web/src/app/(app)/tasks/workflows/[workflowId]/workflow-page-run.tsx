"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { RefinementLogs } from "@/components/refinement-logs";
import { Chip } from "@/components/ui/chip";
import { LANE_CHIPS } from "@/components/workflow-lane-controls";
import { counted } from "@/components/workflow-refinement";
import { BatchChip, reasonText, repositoryRefusal, RoundChip, WorkflowRound } from "@/components/workflow-round";
import { EndRun } from "@/components/workflow-runs";
import { refinementKeys, type Reason, type RefinementOutcomes, type RefinementRound, type RefinementRun, type WorkflowRecords } from "@/data/refinement-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import {
  formatWorkflowGatewayCost,
  formatWorkflowRunCostParts,
  formatWorkflowRunDuration,
} from "@/lib/retained-metrics";
import { formatRelative, formatViewerDate, formatViewerTimestamp } from "@/lib/utils";

import { workflowRoundHref, workflowRunHref, workflowSettingsHref } from "../workflow-addresses";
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

/** One run row on level 3: time, status, link to level 4, figures, End run or Send end report, and service records when present. */
export function WorkflowPageRun({ run, records, owned, userId, linked, disabled = false }: {
  run: WorkflowRun;
  records: WorkflowRecords | null;
  owned: boolean;
  userId: string;
  /** Whether the workflow has a linked repository. */
  linked: boolean;
  /** Disables run and round actions while the parent lane is being deleted. */
  disabled?: boolean;
}) {
  const record = records?.runs?.find((each) => each.lane === run.lane && each.folder === run.folder);
  const outcomes = run.outcomes ?? record?.outcomes;
  const lane = records?.lanes.find((each) => each.name === run.lane);
  // A workflow the service holds nothing of says so once, above; its runs then say nothing.
  const unsent =
    run.ended_at !== null &&
    !record &&
    records !== null &&
    (records.workflow !== null || records.lanes.length > 0);
  const [reportSent, setReportSent] = useState(false);
  // A read that still has no report, after one that had it, was not kept.
  const [hadRecord, setHadRecord] = useState(Boolean(record));
  if (Boolean(record) !== hadRecord) {
    setHadRecord(Boolean(record));
    if (!record) setReportSent(false);
  }
  const rounds = (records?.rounds ?? []).filter((round) => record?.rounds.includes(round.id));
  const newest = rounds.find((round) => round.id === record?.round);
  const earlier = rounds
    .filter((round) => round !== newest)
    .sort((a, b) => (b.createdAt ?? "").localeCompare(a.createdAt ?? ""));
  const client = useQueryClient();
  const costs = formatWorkflowRunCostParts(run);
  if (formatWorkflowGatewayCost(run.gateway_cost) !== null) costs[0] = `gateway ${costs[0]}`;
  const duration = formatWorkflowRunDuration(run);
  /** The owner's button on one round, where the round's record offers it. */
  const retry = (round: RefinementRound) =>
    owned ? <RetryBuild userId={userId} workflowId={run.workflow_id} round={round} disabled={disabled} /> : null;
  return (
    <li aria-label={run.name} className="space-y-1 py-2.5">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            {run.ended_at !== null ? (
              <time className="font-mono text-[11px] text-muted" dateTime={run.ended_at}>
                {new Intl.DateTimeFormat("en-US", {
                  month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
                  timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                }).format(new Date(run.ended_at))}
              </time>
            ) : (
              <span className="font-mono text-[11px] text-muted">{formatViewerDate(run.started_at)}</span>
            )}
            {run.ended_at === null ? <Chip tone="accent">running</Chip> : null}
            {record ? (
              <RunStatus record={record} round={newest} laneOff={lane?.on === false} isNext={lane?.nextRun === run.folder} linked={linked} />
            ) : null}
            {record ? <BatchChip launch={record} /> : null}
          </div>
          <div className="flex flex-wrap items-baseline gap-x-2">
            <Link className="min-w-0 break-words text-[12.5px] font-medium text-accent hover:underline" href={workflowRunHref(run.workflow_id, run.run_id)}>
              {run.name}
            </Link>
            {record && record.traceFiles > 0 ? <span className="font-mono text-[10.5px] text-faint">{counted(record.traceFiles, "trace file")}</span> : null}
          </div>
        </div>
        {owned && run.ended_at === null ? (
          <span>
            <EndRun workflowId={run.workflow_id} lane={run.lane} name={run.name} disabled={disabled} />
          </span>
        ) : null}
        {owned && records && run.ended_at !== null ? (
          <RunActions userId={userId} run={run} record={record} disabled={disabled} />
        ) : null}
      </div>
      <p className="min-w-0 break-words font-mono text-[10.5px] text-faint">
        {duration !== null ? `${duration} · ` : ""}
        {counted(run.session_count, "session")}
        {run.total_tokens !== null ? ` · ${run.total_tokens.toLocaleString()} tokens` : ""}
        {costs.map((part) => ` · ${part}`).join("")}
      </p>
      <details className="text-[11px]">
        <summary className="cursor-pointer text-accent">Usage</summary>
        <p className="min-w-0 break-words font-mono text-[10.5px] text-faint">
          {formatViewerTimestamp(run.ended_at ?? run.started_at)}
          {run.ended_at === null ? ` · updated ${formatViewerTimestamp(run.last_event_at)}` : ""}
        </p>
      </details>
      {owned && record && !disabled ? (
        <RefinementLogs
          key={JSON.stringify([userId, run.workflow_id, record.lane, record.folder])}
          workflowId={run.workflow_id}
          selector={{ lane: record.lane, run: record.folder }}
        />
      ) : null}
      {unsent ? (
        <p role={reportSent ? "status" : undefined} className={`flex flex-wrap items-center gap-2 text-[11px] ${reportSent ? "text-ok" : "text-muted"}`}>
          {reportSent ? "End report sent" : "End report missing"}
          {owned && !reportSent ? (
            <EndRun
              workflowId={run.workflow_id}
              lane={run.lane}
              name={run.name}
              variant="report"
              onSent={() => setReportSent(true)}
              disabled={disabled}
              /** Read the records again, so the row follows the report the service stored. */
              onEnded={() => void client.invalidateQueries({ queryKey: refinementKeys.workflow(userId, run.workflow_id) })}
            />
          ) : null}
        </p>
      ) : null}
      {record?.waiting ? (
        <RefusalLine reason={record.waiting} linked={linked} owned={owned} workflowId={run.workflow_id} lane={run.lane} said={refusalStands(record) && lane?.on !== false} />
      ) : null}
      {record?.board ? <p className="text-[11px] text-err">{record.board}</p> : null}
      {outcomes ? <Grades outcomes={outcomes} /> : null}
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
function RunStatus({
  record,
  round,
  laneOff,
  isNext,
  linked,
}: {
  record: RefinementRun;
  round?: RefinementRound;
  laneOff: boolean;
  isNext: boolean;
  /** Whether the lane has a linked repository. */
  linked: boolean;
}) {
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
  if (record.refinedBy === "start") return <Chip>Before loop · skipped</Chip>;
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
  if (laneOff) return <Chip>Lane off</Chip>;
  // A refusal stands in for the chip, so the row says why nothing starts.
  if (refusalStands(record)) return <Chip tone="warn" className="whitespace-normal text-left">{reasonText(record.waiting as Reason, linked)}</Chip>;
  return <Chip>{isNext ? "Next to refine" : LANE_CHIPS.waiting[0]}</Chip>;
}

/** Whether the refusal takes the status chip's place: the chip's own last branch. */
function refusalStands(record: RefinementRun): boolean {
  return Boolean(
    record.waiting && repositoryRefusal(record.waiting) && record.finished
    && !record.importingSince && !record.round && record.refinedBy !== "start" && record.refinedBy !== "user",
  );
}

/** A refusal under the row: its reason where the chip does not say it, when the attempt was, and the owner's Target link for a repository. */
function RefusalLine({ reason, linked, owned, workflowId, lane, said }: {
  reason: Reason;
  linked: boolean;
  owned: boolean;
  workflowId: string;
  lane: string;
  /** The status chip already shows the reason. */
  said: boolean;
}) {
  const repository = repositoryRefusal(reason);
  const when = reason.lastAttempt;
  if (said && !when && !(owned && repository)) return null;
  return (
    <p className={`flex flex-wrap items-center gap-2 text-[11px] ${repository ? "text-warn" : "text-muted"}`}>
      {said ? null : <CreditRefusalText text={reasonText(reason, linked)} />}
      {when ? <span className="font-mono text-[10.5px]">{formatRelative(when)}</span> : null}
      {owned && repository ? <Link className="text-accent underline" href={workflowSettingsHref(workflowId, lane)}>Target</Link> : null}
    </p>
  );
}

/** A run's graded events in one line, opening to a table by seat (including an all-zero read). */
function Grades({ outcomes }: { outcomes: RefinementOutcomes }) {
  const counts = GRADES.flatMap(([op, one, many]) => {
    const count = outcomes.counts[op];
    return count ? [`${count} ${count === 1 ? one : many}`] : [];
  });
  const [merged, ...others] = GRADES;
  return (
    <details className="text-[11px]">
      <summary className="cursor-pointer text-muted">{counts.length > 0 ? counts.join(" · ") : counted(0, "graded event")}</summary>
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
