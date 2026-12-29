"use client";

import { displayModelName } from "@/lib/self-hosted";
import { retainedCostLabel } from "@/lib/retained-metrics";

import { RowLink } from "@/components/ui/row-link";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";

import { useIdentity } from "@/lib/identity";
import { useWorkbenchNavigation } from "@/lib/workbench-navigation";
import { AnalyzeControl } from "@/components/analyze-control";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { FailureTrace } from "@/components/failure-trace";
import { PersonName } from "@/components/person-name";
import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import type { PersonName as PersonNameData } from "@/data/person-names-client";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { usePersonNames } from "@/data/person-names-hooks";
import { ComparisonVerdicts } from "@/components/measured-verdicts";
import { ADD_JUDGE_HELP, AddJudgePanel } from "./add-judge-panel";
import { STAGE_TONE, stageTone } from "./stage-tone";
import { useRunAgain } from "./use-run-again";
import { CREDENTIAL_SOURCE_LABEL } from "@/lib/credential-catalog";
import { cn, formatSeconds, formatViewerTime } from "@/lib/utils";
import {
  OPERATOR_RUN_GROUP_RETRY_REASONS,
  cancelRunGroup,
  groupBelongsTo,
  pauseRunGroup,
  resumeRunGroup,
  recoverRunGroupResults,
  hasAnalyzableSlots,
  latestVersionKey,
  rerunRunGroup,
  retryRunGroupFailures,
  sourceHref,
  sourceKey,
  type BenchmarkSource,
  type LatestVersionKey,
  type RunGroup,
  type RunGroupProgress,
  type RetryRunGroupFailuresInput,
  type RunGroupOperatorRetryResult,
} from "@/data/run-groups-client";

function targetHarnessLabel(target: RunGroup["targets"][number]): string {
  return target.harnessVersion
    ? `${target.harness}@${target.harnessVersion}`
    : target.harness;
}

/** One line of what the launch snapshot resolved for a target (430): effort,
 *  credential tier, and judge -- whatever is known, `undefined` when none is. */
function targetMetaLine(
  target: RunGroup["targets"][number],
): string | undefined {
  const parts = [
    target.reasoningEffort ? `effort ${target.reasoningEffort}` : null,
    target.credentialSource && target.credentialSource !== "unknown"
      ? CREDENTIAL_SOURCE_LABEL[target.credentialSource]
      : null,
    target.judge
      ? `judge ${displayModelName(target.judge.backend)}${target.judge.model ? ` · ${displayModelName(target.judge.model)}` : ""}`
      : null,
  ].filter((part): part is string => part !== null);
  return parts.length > 0 ? parts.join(" · ") : undefined;
}
import {
  runGroupKey,
  runGroupLineageKey,
  useRunGroup,
  useRunGroupCohort,
  useRunGroupLineage,
  useRunGroupRetryState,
  useViewerRunGroups,
} from "@/data/run-groups-hooks";
import { isActiveRunStatus, type RunStatus } from "@/data/runs-client";
import { useCancelRun } from "@/data/runs-hooks";
import { skillOverlayName } from "@/data/run-skill-overlay";
import { FourRowScroll, heightWithDetailRows } from "@/components/four-row-scroll";
import { modelOrFallback } from "@/lib/team-run";
import { outcomeSummary, VoidTrialLinks } from "./trial-outcomes";
import { RunGroupBuildLogs } from "./run-group-build-logs";
import { taskJobHref } from "./run-link";

/** The labelled columns after the select checkbox, which GroupRow's panel row spans with it. */
const GROUP_COLUMNS = ["Status", "Tasks", "Target", "Rounds", "Progress", "Owner", "Environment", "Submitted"] as const;

/** A trial count with its noun, e.g. "1 trial" or "2 trials". */
const trialCount = (n: number): string => `${n} ${n === 1 ? "trial" : "trials"}`;

/** Keep the run label when there is no authorized workbench action. */
function WorkbenchAction({ label, open, inactiveLabel = label }: {
  label: string;
  open?: () => void;
  inactiveLabel?: string;
}) {
  return open ? (
    <button type="button" className="text-accent hover:underline" onClick={open}>{label}</button>
  ) : <span>{inactiveLabel}</span>;
}

/** Show a failed read unless the workbench recheck already announced that error. */
function WorkbenchReadError({ error, notice, className }: { error: Error; notice: string | null; className?: string }) {
  if (error.message === notice) return null;
  return <p role="alert" className={cn("mt-1 text-err", className)}>{error.message}</p>;
}

/** One group job's Cancel button, which reads "cancel requested" once the server takes it and shows a refusal below. */
function JobCancel({ jobId, cancellation }: { jobId: string; cancellation: ReturnType<typeof useCancelRun> }) {
  const pending = cancellation.pendingIds.has(jobId);
  const refusal = cancellation.errors.get(jobId);
  return (
    <>
      {cancellation.requestedIds.has(jobId) ? (
        <span className="font-mono text-[10.5px] text-warn">cancel requested</span>
      ) : (
        <Button variant="danger" size="sm" disabled={pending} aria-label={`Cancel run ${jobId.slice(0, 8)}`} onClick={() => void cancellation.cancel(jobId)}>
          {pending ? "Cancelling…" : "Cancel"}
        </Button>
      )}
      {refusal ? <span role="alert" className="basis-full text-err">{refusal}</span> : null}
    </>
  );
}

/** A benchmark's run groups, one page at a time; ticking groups (or select-all) opens Add a judge for them. */
export function RunGroupsTable({
  devUserId,
  source,
  initialGroupId,
}: {
  devUserId: string;
  source: BenchmarkSource;
  initialGroupId?: string;
}) {
  const [offset, setOffset] = useState(0);
  const viewportRef = useRef<HTMLDivElement>(null);
  const scopeKey = sourceKey(source);
  const page = { limit: 50, offset } as const;
  const groups = useViewerRunGroups(devUserId, source, page);
  useEffect(() => {
    if (viewportRef.current) viewportRef.current.scrollTop = 0;
  }, [devUserId, scopeKey, offset, groups.data?.offset]);
  const pageItems = groups.data?.items ?? [];
  const pinnedGroupId =
    initialGroupId &&
    !pageItems.some((group) => group.groupId === initialGroupId)
      ? initialGroupId
      : undefined;
  const pinnedGroup = useRunGroup(devUserId, pinnedGroupId);
  const pinnedGroupMatchesDataset =
    pinnedGroup.data !== undefined && groupBelongsTo(pinnedGroup.data, source);
  const currentLinkedGroup =
    pageItems.find((group) => group.groupId === initialGroupId) ??
    (!pinnedGroup.error && pinnedGroupMatchesDataset ? pinnedGroup.data : undefined);
  const linkedScope = JSON.stringify([devUserId, scopeKey, initialGroupId]);
  const [heldLinkedGroup, setHeldLinkedGroup] = useState<{
    scope: string;
    group: RunGroup | undefined;
  }>({ scope: linkedScope, group: currentLinkedGroup });
  // Keep the authorized row mounted while its detail loads; settled responses replace or clear it.
  const linkedGroup = currentLinkedGroup ?? (
    heldLinkedGroup.scope === linkedScope && pinnedGroup.isPending
      ? heldLinkedGroup.group
      : undefined
  );
  if (heldLinkedGroup.scope !== linkedScope || heldLinkedGroup.group !== linkedGroup) {
    setHeldLinkedGroup({ scope: linkedScope, group: linkedGroup });
  }
  const visibleItems = linkedGroup
    ? [linkedGroup, ...pageItems.filter((group) => group.groupId !== linkedGroup.groupId)]
    : pageItems;
  // One names request for the page's distinct owners; an account id is never printed.
  const owners = usePersonNames(visibleItems.map((group) => group.submittedBy));
  // Anyone who can see a group adds a judge to it (principal, 2026-10-23).
  const selectable = visibleItems;
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [addingJudge, setAddingJudge] = useState(false);
  const picked = selectable.filter((group) => selected.has(group.groupId)).map((group) => group.groupId);
  /** Select or clear one group. */
  const toggle = (groupId: string, on: boolean) =>
    setSelected((before) => { const next = new Set(before); if (on) next.add(groupId); else next.delete(groupId); return next; });

  return (
    <section className="surface-card m-4 overflow-hidden sm:m-5">
      <div className="flex items-center justify-between px-3.5 py-2">
        <span className="section-label">run groups</span>
        <span className="flex items-center gap-3 font-mono text-[11px] text-faint">
          {picked.length > 0 && !addingJudge ? (
            <button
              type="button"
              onClick={() => setAddingJudge(true)}
              title={ADD_JUDGE_HELP}
              className="rounded border border-accent px-2 py-1 text-accent"
            >
              Add a judge to {picked.length} selected
            </button>
          ) : null}
          {groups.data ? groups.data.total : "—"}
        </span>
      </div>
      {addingJudge && picked.length > 0 ? (
        <div className="px-3.5 pb-3">
          <AddJudgePanel
            key={picked.join(",")}
            devUserId={devUserId}
            groupIds={picked}
            onCancel={() => setAddingJudge(false)}
          />
        </div>
      ) : null}
      {pinnedGroup.error ? (
        <p role="alert" className="px-4 pb-2 font-mono text-[11.5px] text-err">
          {pinnedGroup.error.message}
        </p>
      ) : pinnedGroup.data && !pinnedGroupMatchesDataset ? (
        <p role="alert" className="px-4 pb-2 font-mono text-[11.5px] text-err">
          Requested run group does not belong to this benchmark.
        </p>
      ) : null}
      {groups.error ? (
        <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
          {groups.error.message}
        </p>
      ) : null}
      {groups.data === undefined && visibleItems.length === 0 && !groups.error ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : visibleItems.length === 0 ? (
        groups.data ? (
          <p className="p-4 font-mono text-[11.5px] text-faint">
            No run groups recorded yet.
          </p>
        ) : null
      ) : (
        <>
          <FourRowScroll label="Run groups" viewportRef={viewportRef} rowSelector="tr[data-group-row]" rowHeight={groupRowHeight}>
          <table className="w-full border-collapse text-[12.5px]">
          <thead className="sticky top-0 z-10 bg-panel">
            <tr className="border-b border-border-soft text-left">
              <th className="px-3.5 py-2">
                <input
                  type="checkbox"
                  aria-label="Select every run group on this page"
                  disabled={selectable.length === 0}
                  checked={selectable.length > 0 && picked.length === selectable.length}
                  onChange={(event) =>
                    setSelected(event.target.checked ? new Set(selectable.map((group) => group.groupId)) : new Set())
                  }
                />
              </th>
              {GROUP_COLUMNS.map((label) => (
                <th
                  key={label}
                  className="section-label px-3.5 py-2 font-semibold"
                >
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {visibleItems.map((group) => (
              <GroupRow
                key={group.groupId}
                group={group}
                owner={owners.data?.get(group.submittedBy)}
                ownersSettled={owners.isSuccess}
                devUserId={devUserId}
                source={source}
                initiallyExpanded={group.groupId === initialGroupId}
                selected={selected.has(group.groupId)}
                onSelect={(on) => toggle(group.groupId, on)}
              />
            ))}
          </tbody>
          </table>
          </FourRowScroll>
          {groups.data && groups.data.total > groups.data.limit ? (
            <div className="flex items-center justify-end gap-2 px-3.5 py-2 font-mono text-[11px] text-faint">
              <span>
                {groups.data.offset + 1}–
                {Math.min(groups.data.offset + groups.data.items.length, groups.data.total)} of {groups.data.total}
              </span>
              <button
                type="button"
                disabled={groups.data.offset === 0}
                onClick={() => setOffset(Math.max(0, offset - groups.data.limit))}
                className="rounded border border-border px-2 py-1 disabled:opacity-40"
              >
                Previous
              </button>
              <button
                type="button"
                disabled={groups.data.offset + groups.data.items.length >= groups.data.total}
                onClick={() => setOffset(offset + groups.data.limit)}
                className="rounded border border-border px-2 py-1 disabled:opacity-40"
              >
                Next
              </button>
            </div>
          ) : null}
        </>
      )}
    </section>
  );
}

/** A group row's height with its panel row, so the viewport counts four whole groups. */
function groupRowHeight(row: HTMLElement): number {
  return heightWithDetailRows(row, "data-group-row");
}

/** One group's row; `selected` ticks its checkbox and `onSelect` reports a tick to the table's selection. */
function GroupRow({
  group: listed,
  owner,
  ownersSettled,
  devUserId,
  source,
  initiallyExpanded,
  selected,
  onSelect,
}: {
  group: RunGroup;
  owner: PersonNameData | undefined;
  ownersSettled: boolean;
  devUserId: string;
  source: BenchmarkSource;
  initiallyExpanded: boolean;
  selected: boolean;
  /** Absent where the table offers no selection. */
  onSelect?: (on: boolean) => void;
}) {
  const [addingJudge, setAddingJudge] = useState(false);
  const { capabilities } = useIdentity();
  // Owners keep lifecycle control over retained runs after execution access changes.
  // Run again and agent retries use the server's current-source permissions.
  const mayControl = listed.submittedBy === devUserId || capabilities.isAdmin;
  const queryClient = useQueryClient();
  const [expanded, setExpanded] = useState(initiallyExpanded);
  const panelId = useId();
  const retryIntent = useRef<RetryRunGroupFailuresInput | null>(null);
  const regradeIntent = useRef<RetryRunGroupFailuresInput | null>(null);
  const latestIntent = useRef<LatestVersionKey | undefined>(undefined);
  const [lineageCursors, setLineageCursors] = useState<(string | null)[]>([
    null,
  ]);
  const [lineagePageIndex, setLineagePageIndex] = useState(0);
  // A replica row with nothing running skips its panel's ready re-read; a frame still re-reads it.
  // Review note: a change committed between the panel's first reads and the stream's ready then waits
  // for the group's next frame; the STA-757 ruling (2026-12-11) accepted that window to read once.
  const catchUp = !listed.summaryFacts || listed.summaryFacts.hasNonterminalChild;
  const detail = useRunGroup(devUserId, expanded ? listed.groupId : undefined, Boolean(listed.summaryFacts) && catchUp);
  const detailNavigation = useWorkbenchNavigation(runGroupKey(devUserId, listed.groupId), detail.refetch, expanded);
  // Review finding (cached detail shown while refetching) shown invalid: those bytes came from
  // a read authorized when it arrived, and the refetch replaces them with the withheld read.
  /** The last detail read, or undefined once a re-read fails, so an old visibility marker is not trusted. */
  const freshDetail = detail.isError ? undefined : detail.data;
  const needsDetail = Boolean(listed.summaryFacts && !freshDetail);
  const group = listed.summaryFacts && freshDetail ? freshDetail : listed;
  // Review finding (authorized viewers should see lineage) shown invalid: the shared row
  // carries one least-privileged verdict for everyone; per-viewer Zero detail is T83.
  const lineageVisible = listed.summaryFacts
    ? freshDetail?.trialDataVisible === true
    : listed.trialDataVisible === true;
  const hasNonterminalChild = group.summaryFacts?.hasNonterminalChild ?? group.children.some((child) =>
    child.status !== null && isActiveRunStatus(child.status),
  );
  /** Each child's org/name by task id; metrics and lineage rows name tasks of this group. */
  const taskNames = new Map(group.children.map((child) => [child.taskId, child.taskName]));
  /** The task's org/name as the group ran it, else its short id. */
  const taskLabel = (taskId: string) => taskNames.get(taskId) ?? `task ${taskId.slice(0, 8)}`;
  /** The failed child the root error came from; absent until the detail read lands. */
  const rootFailureChild = group.rootErrorTaskId
    ? group.children.find((child) => child.taskId === group.rootErrorTaskId) ?? null
    : null;
  /** A cohort exists once every trial of a fingerprinted group is graded; both the fetch and the box read it. */
  const showCohort = group.trialDataVisible && !hasNonterminalChild && group.comparisonFingerprint != null;
  const cohort = useRunGroupCohort(devUserId, group.groupId, expanded && showCohort, catchUp);
  const lineagePage = { limit: 50, cursor: lineageCursors[lineagePageIndex] ?? null };
  const lineage = useRunGroupLineage(devUserId, group.groupId, lineagePage, expanded && lineageVisible, catchUp);
  const shownLineage = expanded && !lineage.error ? lineage.data : undefined;
  const lineageNavigation = useWorkbenchNavigation(
    runGroupLineageKey(devUserId, group.groupId, lineagePage.limit, lineagePage.cursor),
    lineage.refetch,
    expanded && lineageVisible,
  );

  /** Offer a deliberate recheck of the same page that supplied the target. */
  function workbenchAction(taskId: string, jobId: string | null = null, fromLineage = false) {
    const source = fromLineage ? lineage : detail;
    const navigation = fromLineage ? lineageNavigation : detailNavigation;
    /** Read only the explicit viewer targets supplied for this snapshot. */
    function destination(read: { workbenchTargets?: RunGroup["workbenchTargets"] }) {
      const targets = read.workbenchTargets;
      if (jobId) return taskJobHref(jobId, targets?.jobs[jobId]);
      return targets?.tasks.includes(taskId) ? `/tasks/${taskId}` : null;
    }
    return source.isSuccess && source.fetchStatus === "idle" && destination(source.data)
      ? () => { void navigation.open(destination); }
      : undefined;
  }
  // Retry state describes owner/operator actions; shared evidence uses lineage.
  const retryState = useRunGroupRetryState(
    devUserId,
    group.groupId,
    expanded && mayControl,
    catchUp,
  );
  const mayRunAgain = mayControl && retryState.data?.canRunAgain === true;
  /** Work Pause or Cancel can still stop: a live child, or a failure the scheduler may retry. */
  const hasStoppableWork = hasNonterminalChild || (retryState.data?.pendingCount ?? 0) > 0;
  /** Cancel, pause and resume each change the group row and the list it sits in. */
  const refreshGroup = async () => {
    await Promise.all([
      queryClient.invalidateQueries({
        queryKey: ["run-group", devUserId, group.groupId],
        exact: true,
      }),
      queryClient.invalidateQueries({
        queryKey: ["run-groups", devUserId, sourceKey(source)],
      }),
    ]);
  };
  const cancellation = useMutation({
    mutationFn: () => cancelRunGroup(group.groupId),
    onSuccess: refreshGroup,
  });
  // Review finding (an admin gets a 404 cancelling a private job) shown invalid: a group holding one is
  // owner_only, and no list, read, lineage or replica key gives it to anyone but its submitter.
  const jobCancel = useCancelRun();
  // Review finding (a task on two rows would lose its Cancel) shown invalid: the read builds one child per task.
  /** Tasks with one current job have Cancel on their task row, so their lineage rows do not repeat it. */
  const singleJobTaskIds = new Set(group.children.filter((child) => child.currentJobId !== null).map((child) => child.taskId));
  const pausing = useMutation({
    mutationFn: (pause: boolean) =>
      pause ? pauseRunGroup(group.groupId) : resumeRunGroup(group.groupId),
    onSuccess: refreshGroup,
  });
  /** Pause and Cancel race for the group row, so neither is offered while the other runs. */
  const controlPending = pausing.isPending || cancellation.isPending;
  const paused = Boolean(group.pausedAt) && !group.cancelRequestedAt;
  // A custom benchmark's Run scores lists the new run too, so its read goes stale with it.
  const rerun = useRunAgain(() =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: ["run-groups", devUserId, sourceKey(source)] }),
      ...(source.kind === "custom"
        ? [
            queryClient.invalidateQueries({
              queryKey: customBenchmarkKeys.rounds(devUserId, source.id),
            }),
          ]
        : []),
    ]),
  );
  const retryableCount = retryState.data?.retryableCount ?? 0;
  const regradableCount = retryState.data?.regradableCount ?? 0;
  const regradeWithheld = Object.entries(retryState.data?.regradeSkippedDetails ?? {});
  // Review (PR 2618): a name lets it carry the doc comment Code rule 2 requires, which
  // the inline arrow lacked (Codex review of 75c46abcb); it adds no other layer.
  /** One status line per refusal a press would name, with the runs it covers. */
  const withheldLine = ([reason, count]: [string, number]) => (
    <span key={reason} role="status" className="text-warn">
      {count} × <CreditRefusalText text={reason} />
    </span>
  );
  // A rerun and a regrade both replace slots, so both refresh the same reads.
  const refreshAfterRetry = () =>
    Promise.all([
      refreshGroup(),
      queryClient.invalidateQueries({
        queryKey: ["run-group-lineage", devUserId, group.groupId],
      }),
      queryClient.invalidateQueries({
        queryKey: ["run-group-retry-state", devUserId, group.groupId],
      }),
      queryClient.invalidateQueries({ queryKey: ["runs"] }),
    ]);
  const voidRerunCount = retryState.data?.voidRerunCount ?? 0;
  // Reruns cover void and failed trials of succeeded jobs, so the label names neither.
  let retryLabel = "Retry failed";
  if (voidRerunCount > 0 && voidRerunCount === retryableCount) {
    retryLabel = `Rerun ${trialCount(voidRerunCount)}`;
  } else if (voidRerunCount > 0) {
    retryLabel = "Retry failed and rerun trials";
  }
  // Retrying a cancelled group reruns what its cancel stopped and reopens it.
  if (group.cancelRequestedAt) retryLabel = "Retry cancelled group";
  const retryEstimate = roundUpToCents(retryState.data?.retryableEstimatedUsd ?? "0");
  const retry = useMutation({
    mutationFn: () => {
      if (retryableCount === 0) {
        throw new Error("No retryable failed runs remain.");
      }
      // A kept intent is for a resend of the same request after a lost response.
      const intent = (retryIntent.current ??= {
        idempotencyKey: crypto.randomUUID(),
        reasonCodes: OPERATOR_RUN_GROUP_RETRY_REASONS,
        maxReplacements: 256,
      });
      return retryRunGroupFailures(group.groupId, intent);
    },
    onSuccess: async () => {
      retryIntent.current = null;
      await refreshAfterRetry();
    },
  });
  const regrade = useMutation({
    mutationFn: () => {
      const intent = (regradeIntent.current ??= {
        idempotencyKey: crypto.randomUUID(),
        reasonCodes: OPERATOR_RUN_GROUP_RETRY_REASONS,
        maxReplacements: 256,
        action: "regrade",
      });
      return retryRunGroupFailures(group.groupId, intent);
    },
    onSuccess: async () => {
      regradeIntent.current = null;
      await refreshAfterRetry();
    },
  });
  const newerVersionTaskIds = retryState.data?.newerVersionTaskIds ?? [];
  // Use latest version: a new run of the failed tasks the benchmark holds newer versions of.
  const latest = useMutation({
    mutationFn: () => {
      latestIntent.current = latestVersionKey(latestIntent.current, newerVersionTaskIds);
      return rerunRunGroup(group.groupId, latestIntent.current.key, "newer_versions");
    },
    onSuccess: async () => {
      latestIntent.current = undefined;
      await Promise.all([
        refreshAfterRetry(),
        ...(source.kind === "custom"
          ? [queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.rounds(devUserId, source.id) })]
          : []),
      ]);
    },
  });
  const recoverableCount = retryState.data?.recoverableCount ?? 0;
  const recover = useMutation({
    mutationFn: () => recoverRunGroupResults(group.groupId),
    onSuccess: async () => {
      await Promise.all([
        refreshGroup(),
        queryClient.invalidateQueries({
          queryKey: ["run-group-retry-state", devUserId, group.groupId],
        }),
        queryClient.invalidateQueries({ queryKey: ["runs"] }),
      ]);
    },
  });
  const summary = groupSummary(group);
  return (
    <>
      <tr data-group-row className={cn("border-b border-border-soft align-top", expanded ? "border-b-0" : null)}>
        <td className="px-3.5 py-2.5">
          {onSelect ? (
            <input
              type="checkbox"
              aria-label={`Select run group ${group.groupId.slice(0, 8)}`}
              checked={selected}
              onChange={(event) => onSelect(event.target.checked)}
            />
          ) : null}
        </td>
        <td className="px-3.5 py-2.5">
          <Chip tone={summary.tone} aria-label={!group.trialDataVisible ? "Run group details withheld" : undefined}>{summary.label}</Chip>
          {group.stockout ? (
            <div className="mt-1">
              <span className="font-mono text-[10.5px] text-warn">
                {stockoutLabel(group.stockout)}
              </span>
            </div>
          ) : null}
          {group.quotaPaced ? (
            <div className="mt-1">
              {group.quotaPaced.quotaConsoleUrl ? (
                <a
                  href={group.quotaPaced.quotaConsoleUrl}
                  target="_blank"
                  rel="noreferrer"
                  className="font-mono text-[10.5px] text-warn hover:underline"
                >
                  {quotaPacedLabel(group.quotaPaced)}
                </a>
              ) : (
                <span className="font-mono text-[10.5px] text-warn">
                  {quotaPacedLabel(group.quotaPaced)}
                </span>
              )}
            </div>
          ) : null}
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
          {group.trialDataVisible ? (
            <span>
              {group.progress.terminalCount ?? 0} of {group.selectedTaskCount} tasks terminal
            </span>
          ) : <span>—</span>}
          <details
            open={expanded}
            className="mt-1 text-faint"
            onToggle={(event) => setExpanded(event.currentTarget.open)}
          >
            <summary aria-controls={panelId} className="cursor-pointer">{group.groupId.slice(0, 8)}</summary>
          </details>
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
          {group.targets.length === 0 ? (
            <span>—</span>
          ) : (
            <div className="grid gap-1.5">
              {group.comparisonId ? (
                // Siblings of one version comparison carry the same short tag.
                <span
                  className="text-[10.5px] text-faint"
                  title={`Launched with the other groups tagged comparison ${group.comparisonId.slice(0, 8)} to compare them`}
                >
                  comparison {group.comparisonId.slice(0, 8)}
                </span>
              ) : null}
              {group.trialDataVisible && group.comparisonId ? <ComparisonVerdicts groupIds={[group.groupId]} comparisonId={group.comparisonId} only={group.groupId} /> : null}
              {group.skillOverlay ? (
                <span
                  className="text-[10.5px] text-faint"
                  title={`Uploaded skills replaced ${group.skillOverlay.folders.join(", ")} in each task image`}
                >
                  prompts: {skillOverlayName(group.skillOverlay)}
                </span>
              ) : group.comparisonId && (!listed.summaryFacts || Boolean(freshDetail)) && mayControl ? (
                <span className="text-[10.5px] text-faint">prompts: image&apos;s skills</span>
              ) : null}
              {group.targets.map((target) => (
                <span key={`${targetHarnessLabel(target)}:${target.modelName ?? ""}`}>
                  <span>{targetHarnessLabel(target)}</span>
                  <span className="block text-[10.5px] text-faint">
                    {modelOrFallback(target.harness, displayModelName(target.modelName), "runtime default")}
                  </span>
                  {targetMetaLine(target) ? (
                    <span className="block text-[10.5px] text-faint">
                      {targetMetaLine(target)}
                    </span>
                  ) : null}
                </span>
              ))}
            </div>
          )}
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
          <span>
            {group.nAttempts} rounds · pass@{group.nAttempts} enabled
          </span>
          <span className="block text-[10.5px] text-faint">
            {group.plannedTrialCount} planned trials
          </span>
        </td>
        <td className="px-3.5 py-2.5">
          {group.trialDataVisible ? (
            <>
              <div className="flex flex-wrap gap-1">
                <Chip>{group.progress.queuedCount ?? 0} queued</Chip>
                {(group.progress.placingCount ?? 0) > 0 ? (
                  <Chip tone={STAGE_TONE.placing}>{group.progress.placingCount} placing</Chip>
                ) : null}
                {(group.progress.acquiringCapacityCount ?? 0) > 0 ? (
                  <Chip tone={STAGE_TONE.acquiring_capacity}>
                    {group.progress.acquiringCapacityCount} acquiring capacity
                  </Chip>
                ) : null}
                {(group.progress.bootingCount ?? 0) > 0 ? (
                  <Chip tone={STAGE_TONE.booting}>{group.progress.bootingCount} booting</Chip>
                ) : null}
                <Chip tone={STAGE_TONE.running}>{activeAgentCount(group)} running</Chip>
                {(group.progress.gradingCount ?? 0) > 0 ? (
                  <Chip tone={STAGE_TONE.grading}>{group.progress.gradingCount} grading</Chip>
                ) : null}
                <Chip tone="ok">{group.progress.succeededCount ?? 0} succeeded</Chip>
                {(group.progress.failedCount ?? 0) > 0 ? (
                  <Chip tone="err">{group.progress.failedCount} failed</Chip>
                ) : null}
                {(group.progress.cancelledCount ?? 0) > 0 ? (
                  <Chip tone="warn">{group.progress.cancelledCount} cancelled</Chip>
                ) : null}
              </div>
              {phaseProgressLine(group.progress) ? (
                <span className="mt-1 block font-mono text-[10.5px] text-faint">
                  {phaseProgressLine(group.progress)}
                </span>
              ) : null}
              {group.maxConcurrency ? (
                <span className="block pt-1 text-[10.5px] text-faint">
                  {`${group.progress.runningCount ?? 0} of ${group.selectedTaskCount} tasks running · ` +
                    `at most ${group.maxConcurrency} trials at once`}
                </span>
              ) : null}
            </>
          ) : <span>—</span>}
        </td>
        <td className="px-3.5 py-2.5 text-[11.5px] text-muted">
          <PersonName person={owner} settled={ownersSettled} />
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
          {group.environment}
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11px] text-faint">
          <time dateTime={group.createdAt} suppressHydrationWarning>
            {new Date(group.createdAt).toLocaleString()}
          </time>
        </td>
      </tr>
      {/* Stays mounted while collapsed, as the closed details body did. The wrapper's inline-size
          containment keeps the whole panel's text out of the table's column widths. */}
      <tr data-group-panel className={cn("border-b border-border-soft align-top", expanded ? null : "hidden")}>
        <td id={panelId} colSpan={GROUP_COLUMNS.length + 1} className="px-3.5 pb-2.5 font-mono text-[11.5px] text-faint [overflow-wrap:anywhere]">
          <div className="[contain:inline-size]">
            {detailNavigation.notice && (
              <p role="alert" className="text-err">{detailNavigation.notice}</p>
            )}
            <div className="mt-1">
              <RowLink
                href={`${sourceHref(source)}?view=runs&group=${group.groupId}`}
                aria-label={`run group ${group.groupId}`}
                className="hover:underline"
              >
                open durable group
              </RowLink>
            </div>
            <div className="mt-2 grid gap-1.5">
              <span>
                {group.totalTaskCount === null
                  ? `${group.selectedTaskCount} selected tasks · historical total not retained`
                  : `${group.selectedTaskCount} of ${group.totalTaskCount} selected tasks`}
              </span>
              {group.trialDataVisible ? (
                <>
                  <span>
                    {group.attempts.completeCount} of {group.attempts.totalCount} attempts complete
                  </span>
                  <div className="flex flex-wrap gap-1">
                    <Chip tone="ok">{group.attempts.scoredCount} scored</Chip>
                    {(group.attempts.noAnswerCount ?? 0) > 0 ? (
                      <Chip tone="warn">{group.attempts.noAnswerCount} no answer</Chip>
                    ) : null}
                    {(group.attempts.refusalCount ?? 0) > 0 ? (
                      <Chip tone="warn">{group.attempts.refusalCount} refusal</Chip>
                    ) : null}
                    {(group.attempts.failedCount ?? 0) > 0 ? (
                      <Chip tone="err">{group.attempts.failedCount} failed</Chip>
                    ) : null}
                    <Chip tone="warn">{group.attempts.voidCount} void</Chip>
                    <Chip>{group.attempts.unscoredCount} unscored</Chip>
                  </div>
                </>
              ) : (
                <span>—</span>
              )}
              {group.rootError == null ? null : (
                <div role="alert" aria-label="Run group failure">
                  <FailureTrace
                    taskLabel={rootFailureChild ? taskLabel(rootFailureChild.taskId) : null}
                    stage={rootFailureChild?.failureStage ?? null}
                    reason={rootFailureChild?.failureReason ?? null}
                    message={group.rootError}
                    trialId={group.rootErrorTrialId ?? rootFailureChild?.failureTrialId ?? null}
                    devUserId={devUserId}
                    canReadRunFolder={mayControl}
                  />
                </div>
              )}
              {/* Review (2026-11-18), shown invalid: any failure with a trial gets the button, since
                  matching "buildx" in the error text would be a special case; its logs are listed
                  only when pressed, so an unrelated failure costs no tree read until someone asks.
                  The dated "shown invalid" preface is the marker Git rule 8 asks for, so it stays. */}
              {group.rootError != null && group.rootErrorTrialId != null && mayControl ? (
                <RunGroupBuildLogs trialId={group.rootErrorTrialId} devUserId={devUserId} />
              ) : null}
              <div className="flex flex-wrap gap-2">
                {group.elapsedSeconds === null ? null : (
                  <span>{formatSeconds(group.elapsedSeconds)} elapsed</span>
                )}
                {group.costUsd === null && group.retainedMetrics?.estimated_cost_usd == null && group.retainedMetrics?.known_cost_usd == null ? null : (
                  <span>{retainedCostLabel(group.costUsd, group.retainedMetrics)}{group.retainedMetrics ? "" : " retained cost"}</span>
                )}
              </div>
              {group.harborAggregates.length === 0 ? null : (
                <FourRowScroll
                  label={`Harbor metrics of group ${group.groupId.slice(0, 8)}`}
                  rowSelector="div[data-aggregate-row]"
                >
                  <div className="grid gap-1.5">
                    {group.harborAggregates.map((aggregate, aggregateIndex) => (
                      <div
                        key={`${aggregate.jobId}:${aggregate.evalName}`}
                        data-aggregate-row={aggregateIndex}
                      >
                        <div
                          className="flex flex-wrap gap-2 text-muted"
                          aria-label={`Harbor aggregate for ${taskLabel(aggregate.taskId)}, eval ${aggregate.evalName}, job ${aggregate.jobId.slice(0, 8)}`}
                        >
                          <WorkbenchAction label={taskLabel(aggregate.taskId)} open={workbenchAction(aggregate.taskId)} />
                          <span>{aggregate.evalName}</span>
                          <span>job {aggregate.jobId.slice(0, 8)}</span>
                        </div>
                        {aggregate.metrics.map((metrics, index) => (
                          <div key={index} className="flex flex-wrap gap-2">
                            {Object.entries(metrics).map(([dimension, value]) => (
                              <span key={dimension}>{dimension} {value}</span>
                            ))}
                          </div>
                        ))}
                        {Object.keys(aggregate.passAtK).length === 0 ? (
                          <span>pass@k not available</span>
                        ) : (
                          <div className="flex flex-wrap gap-2">
                            {Object.entries(aggregate.passAtK).map(([k, value]) => (
                              <span key={k}>pass@{k} {value}</span>
                            ))}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                </FourRowScroll>
              )}
              {!showCohort ? null : (
                <section className="mt-2 rounded border border-border-soft p-2">
                  <span className="section-label">comparable cohort</span>
                  {cohort.error ? (
                    <p role="alert" className="mt-1 text-err">
                      {cohort.error.message}
                    </p>
                  ) : cohort.data === undefined ? (
                    <p className="mt-1">loading cohort…</p>
                  ) : "ineligibleReason" in cohort.data ? (
                    <p className="mt-1">{cohort.data.ineligibleReason}</p>
                  ) : (
                    <>
                      <p className="mt-1 text-muted">
                        {cohort.data.runCount} graded runs ·{" "}
                        {cohort.data.contributorCount} contributors
                      </p>
                      <dl className="mt-2 grid gap-1">
                        <div>
                          <dt className="text-muted">Task set</dt>
                          <dd className="break-all">{group.taskSetDigest}</dd>
                        </div>
                        <div>
                          <dt className="text-muted">Targets</dt>
                          {group.targets.map((target) => (
                            <dd
                              key={`${targetHarnessLabel(target)}:${target.modelName ?? ""}`}
                            >
                              {[targetHarnessLabel(target), modelOrFallback(target.harness, displayModelName(target.modelName), "runtime default")].filter(Boolean).join(" · ")}
                              {targetMetaLine(target) ? (
                                <span className="block text-[10.5px] text-faint">
                                  {targetMetaLine(target)}
                                </span>
                              ) : null}
                            </dd>
                          ))}
                        </div>
                        <div>
                          <dt className="text-muted">Environment</dt>
                          <dd>{group.environment}</dd>
                        </div>
                        <div>
                          <dt className="text-muted">Attempt policy</dt>
                          <dd>Harbor n_attempts = {group.nAttempts}</dd>
                        </div>
                        <div>
                          <dt className="text-muted">Fingerprint</dt>
                          <dd>{cohort.data.fingerprint.version}</dd>
                          <dd className="break-all">{cohort.data.fingerprint.digest}</dd>
                        </div>
                      </dl>
                      <p className="mt-2 text-muted">
                        Fingerprint also covers provider route, normalized harness
                        parameters, judge and grader configuration, verifier and
                        task-bundle digests, and environment capabilities.
                      </p>
                    </>
                  )}
                </section>
              )}
              {group.trialDataVisible && group.cancelRequestedAt ? (
                <span role="status" aria-label="Cancellation" className="text-warn">
                  {hasNonterminalChild
                    ? `cancelling — queued trials stopped; ${group.progress.runningCount} running ${
                        group.progress.runningCount === 1 ? "trial" : "trials"
                      } finishing and grading`
                    : "cancelled — queued trials stopped; launched trials finished and graded"}
                </span>
              ) : (
                <>
                  {group.trialDataVisible && paused ? (
                    <span role="status" aria-label="Pause" className="text-warn">
                      {`paused — ${group.progress.queuedCount} queued ${
                        group.progress.queuedCount === 1 ? "trial waits" : "trials wait"
                      }; ${group.progress.runningCount} running ${
                        group.progress.runningCount === 1 ? "trial" : "trials"
                      } finishing and grading`}
                    </span>
                  ) : null}
                  {mayControl && (paused || hasStoppableWork) ? (
                    <button
                      type="button"
                      disabled={controlPending}
                      onClick={() => pausing.mutate(!paused)}
                      title={
                        paused
                          ? "Queued trials launch again."
                          : "Holds queued trials and retries; running trials finish and grade."
                      }
                      className="w-fit rounded border border-accent px-2 py-1 text-accent disabled:opacity-40"
                    >
                      {pausing.isPending
                        ? paused ? "Resuming…" : "Pausing…"
                        : paused ? "Resume group" : "Pause group"}
                    </button>
                  ) : null}
                  {hasStoppableWork && mayControl ? (
                    <button
                      type="button"
                      disabled={controlPending}
                      onClick={() => { if (mayControl) cancellation.mutate(); }}
                      title="Stops queued trials; running trials finish and grade."
                      className="w-fit rounded border border-warn px-2 py-1 text-warn disabled:opacity-40"
                    >
                      {cancellation.isPending ? "Cancelling…" : "Cancel group"}
                    </button>
                  ) : null}
                </>
              )}
              {/* Mounted only while open, so rows fetch nothing; a group with runs still going
                  or failures awaiting a retry is analyzed over what it has (R4). */}
              {expanded ? (
                <AnalyzeControl target={{ kind: "run_group", groupId: group.groupId }} launchable={hasAnalyzableSlots(group) && mayControl} />
              ) : null}
              {cancellation.error ? (
                <span role="alert" className="text-err">
                  {cancellation.error.message}
                </span>
              ) : null}
              {pausing.error ? (
                <span role="alert" className="text-err">
                  {pausing.error.message}
                </span>
              ) : null}
              {hasNonterminalChild || !mayControl ? null : (
                <button
                  type="button"
                  disabled={rerun.isPending || !mayRunAgain}
                  onClick={() => { if (mayRunAgain) rerun.mutate(group); }}
                  title={
                    !mayRunAgain
                      ? "Current execution permission is required to run again."
                      : group.comparisonId
                      ? "Runs every version of this comparison again, not this one alone, on the source's current tasks."
                      : "Runs this launch again, every target, on the source's current tasks."
                  }
                  className="w-fit rounded border border-accent px-2 py-1 text-accent disabled:opacity-40"
                >
                  {rerun.isPending
                    ? "Starting…"
                    : group.comparisonId
                      ? "Run comparison again"
                      : "Run again"}
                </button>
              )}
              {rerun.error ? (
                <span role="alert" className="text-err">
                  <CreditRefusalText text={rerun.error.message} />
                </span>
              ) : rerun.isSuccess ? (
                <span role="status" className="text-ok">
                  {group.comparisonId
                    ? "Started the whole comparison again; its runs are listed above."
                    : "Started a new run; it is listed above."}
                </span>
              ) : null}
              {retryState.data && retryState.data.pendingCount > 0 ? (
                <span>
                  {retryState.data.pendingCount} failed runs await automatic retry exhaustion
                </span>
              ) : null}
              {/* 182: a compact pending-retry summary, additive block. Uses
                  the retry-state's own failed-slot total as the denominator
                  -- attempts.failedCount is a different axis (trial outcomes,
                  not current-slot retry eligibility) and never lines up with
                  it (Macroscope PR 244 review). */}
              {retryState.data && retryState.data.pendingCount > 0 ? (
                <Chip tone="warn">
                  {retryState.data.pendingCount}/
                  {retryState.data.pendingCount +
                    retryState.data.retryableCount +
                    retryState.data.unavailableCount}{" "}
                  awaiting retry evaluation
                </Chip>
              ) : null}
              {retryState.data && retryState.data.unavailableCount > 0 ? (
                <span>
                  {retryState.data.unavailableCount} failed or cancelled runs are not
                  retried
                </span>
              ) : null}
              {retryState.error ? (
                <span role="alert" className="text-err">
                  {retryState.error.message}
                </span>
              ) : null}
              {recoverableCount > 0 ? (
                <div className="flex flex-wrap items-center gap-2">
                  <span>
                    {recoverableCount} finished on the VM; only reading the result failed
                  </span>
                  {mayControl ? <button
                    type="button"
                    disabled={recover.isPending}
                    onClick={() => { if (mayControl) recover.mutate(); }}
                    className="rounded border border-accent px-2 py-1 text-accent disabled:opacity-40"
                  >
                    {recover.isPending ? "Recovering…" : "Recover results (free)"}
                  </button> : null}
                </div>
              ) : null}
              {recover.error ? (
                <span role="alert" className="text-err">
                  <CreditRefusalText text={recover.error.message} />
                </span>
              ) : null}
              {retryableCount > 0 ? (
                <div className="flex flex-wrap items-end gap-2">
                  {mayControl ? <button
                    type="button"
                    disabled={retry.isPending}
                    onClick={() => { if (mayControl) retry.mutate(); }}
                    className="rounded border border-accent px-2 py-1 text-accent disabled:opacity-40"
                  >
                    {retry.isPending ? "Retrying…" : retryLabel}
                  </button> : null}
                  <span className="text-muted">
                    estimated ${retryEstimate} for {retryableCount} runs
                    {voidRerunCount > 0 ? ` (${trialCount(voidRerunCount)} to rerun)` : ""}
                    {group.cancelRequestedAt ? "; reopens the group" : ""}
                  </span>
                </div>
              ) : null}
              {retry.data ? <OperatorRetryResult result={retry.data} /> : null}
              {retry.error ? (
                <span role="alert" className="text-err">
                  <CreditRefusalText text={retry.error.message} />
                </span>
              ) : null}
              {/* Review (PR 2618): the principal asked for each withheld reason here (issue
                  2436), in the press's own keys, so one line per distinct refusal stays. */}
              {regradableCount > 0 || regradeWithheld.length > 0 ? (
                <div className="flex flex-wrap items-end gap-2">
                  {regradableCount > 0 ? (
                    <>
                      {mayControl ? <button
                        type="button"
                        disabled={regrade.isPending}
                        onClick={() => { if (mayControl) regrade.mutate(); }}
                        className="rounded border border-accent px-2 py-1 text-accent disabled:opacity-40"
                      >
                        {regrade.isPending ? "Regrading…" : "Regrade"}
                      </button> : null}
                      <span className="text-muted">
                        {regradableCount} failed at grading; grades them again{retryState.data?.regradeOnNewest ? " on the newest version" : ""} without running the agent
                      </span>
                    </>
                  ) : null}
                  {regradeWithheld.map(withheldLine)}
                </div>
              ) : null}
              {regrade.data ? <OperatorRetryResult result={regrade.data} /> : null}
              {regrade.error ? (
                <span role="alert" className="text-err">
                  <CreditRefusalText text={regrade.error.message} />
                </span>
              ) : null}
              {/* Review finding shown invalid: the server lists no newer ids for a compared
                  run (`newer_version_task_ids`), so the count is 0 there and a second gate
                  here would state the rule twice. */}
              {/* Review finding shown invalid: a rerun whose answer was lost is its own row in
                  this table, so this button is not the only way to it once the list empties. */}
              {mayControl && newerVersionTaskIds.length > 0 ? (
                <div className="flex flex-wrap items-end gap-2">
                  {/* Review finding shown invalid: the guide's "Failed" rule counts a void
                      trial as failed, so the line below keeps the guide's word. */}
                  <button
                    type="button"
                    disabled={latest.isPending}
                    onClick={() => latest.mutate()}
                    className="rounded border border-accent px-2 py-1 text-accent disabled:opacity-40"
                  >
                    {latest.isPending ? "Starting…" : "Use latest version"}
                  </button>
                  <span className="text-muted">
                    {newerVersionTaskIds.length === 1
                      ? "1 failed task has a newer version in the benchmark; runs it as a new run on that version"
                      : `${newerVersionTaskIds.length} failed tasks have a newer version in the benchmark; runs them as a new run on that version`}
                  </span>
                </div>
              ) : null}
              {latest.data ? (
                <span
                  role="status"
                  aria-label="Use latest version result"
                  className="flex flex-wrap items-center gap-2 text-ok"
                >
                  Started a new run on the latest versions.
                  <RowLink
                    href={`${sourceHref(source)}?view=runs&group=${latest.data.groupId}`}
                    className="rounded border border-accent px-2 py-1 text-accent"
                  >
                    Open the new run
                  </RowLink>
                </span>
              ) : null}
              {latest.error ? (
                <span role="alert" className="text-err">
                  <CreditRefusalText text={latest.error.message} />
                </span>
              ) : null}
              {onSelect && (group.attempts.scoredCount ?? 0) > 0 ? (
                addingJudge ? (
                  <AddJudgePanel
                    devUserId={devUserId}
                    groupIds={[group.groupId]}
                    onCancel={() => setAddingJudge(false)}
                  />
                ) : (
                  <div className="flex flex-wrap items-end gap-2">
                    <button
                      type="button"
                      onClick={() => setAddingJudge(true)}
                      className="rounded border border-accent px-2 py-1 text-accent"
                    >
                      Add a judge
                    </button>
                    <span className="text-muted">{ADD_JUDGE_HELP}</span>
                  </div>
                )
              ) : null}
            </div>
            {needsDetail && expanded && detail.error && (
              <WorkbenchReadError error={detail.error} notice={detailNavigation.notice} className="font-mono text-[11.5px]" />
            )}
            {needsDetail && expanded && !detail.error && (
              <p className="mt-1 font-mono text-[11.5px] text-muted">Loading the group&apos;s jobs…</p>
            )}
            {!needsDetail && group.trialDataVisible && (
            <div className="mt-1"><FourRowScroll label={`Jobs in group ${group.groupId.slice(0, 8)}`} rowSelector="li[data-child-row]">
            <ul className="grid gap-1">
              {group.children.map((child) => (
                <li key={child.jobId} data-child-row className="flex flex-wrap gap-2">
                  <WorkbenchAction label={taskLabel(child.taskId)} open={workbenchAction(child.taskId)} />
                  <WorkbenchAction
                    label={child.currentJobId === null ? `executions of ${child.jobId.slice(0, 8)}` : `job ${child.currentJobId.slice(0, 8)}`}
                    inactiveLabel={child.currentJobId ? `job ${child.currentJobId}` : undefined}
                    open={workbenchAction(child.taskId, child.currentJobId)}
                  />
                  <Chip tone={child.status === null ? "neutral" : stageTone(child.stage, CHILD_STATUS_TONE[child.status])}>
                    {child.stage ?? child.status ?? "—"}
                  </Chip>
                  {outcomeSummary(child.outcomes) === "" ? null : (
                    <Chip tone={(child.voidTrials?.length ?? 0) > 0 ? "warn" : undefined}>
                      {outcomeSummary(child.outcomes)}
                    </Chip>
                  )}
                  {mayControl && child.currentJobId && child.status && isActiveRunStatus(child.status) ? (
                    <JobCancel jobId={child.currentJobId} cancellation={jobCancel} />
                  ) : null}
                  <div className="basis-full">
                    <VoidTrialLinks trials={child.voidTrials ?? []} />
                  </div>
                  {isNil(child.error) &&
                  isNil(child.failureStage) &&
                  isNil(child.failureReason) ? null : (
                    <div role="alert" aria-label="Child run failure" className="basis-full">
                      <FailureTrace
                        stage={child.failureStage}
                        reason={child.failureReason}
                        message={child.error ?? null}
                        trialId={child.failureTrialId}
                        devUserId={devUserId}
                        canReadRunFolder={mayControl}
                      />
                    </div>
                  )}
                </li>
              ))}
            </ul></FourRowScroll></div>
            )}
            {lineageVisible ? (
            <div className="mt-3 border-t border-border-soft pt-2">
              <span className="section-label">execution lineage</span>
              {lineageNavigation.notice && <p role="alert" className="text-err">{lineageNavigation.notice}</p>}
              {lineage.error && <WorkbenchReadError error={lineage.error} notice={lineageNavigation.notice} />}
              {!lineage.error && !shownLineage && <p className="mt-1">loading lineage…</p>}
              {shownLineage?.items.length === 0 && <p className="mt-1">No retained execution lineage.</p>}
              {shownLineage && shownLineage.items.length > 0 && (
                <>
                  <div className="mt-1"><FourRowScroll key={lineagePageIndex} label={`Execution lineage of group ${group.groupId.slice(0, 8)}`} rowSelector="li[data-lineage-row]">
                  <ul className="grid gap-1.5">
                    {shownLineage.items.map((execution) => (
                      <li
                        data-lineage-row
                        key={`${execution.slotId}:${execution.attemptNumber}`}
                        className="rounded border border-border-soft px-2 py-1.5"
                      >
                        <div className="flex flex-wrap items-center gap-2">
                          <Chip tone={CHILD_STATUS_TONE[execution.status]}>
                            {execution.isCurrent ? "current" : "replaced"} · {execution.status}
                          </Chip>
                          <span>
                            <WorkbenchAction label={taskLabel(execution.taskId)} open={workbenchAction(execution.taskId, null, true)} />{" "}
                            · target {execution.targetOrdinal + 1} · round {execution.sampleOrdinal + 1}
                          </span>
                          <WorkbenchAction
                            label={`job ${execution.jobId.slice(0, 8)}`}
                            inactiveLabel={`job ${execution.jobId}`}
                            open={workbenchAction(execution.taskId, execution.jobId, true)}
                          />
                          {outcomeSummary(execution.jobOutcomes) === "" ? null : (
                            <Chip tone={execution.jobOutcomes.void > 0 ? "warn" : undefined}>
                              {outcomeSummary(execution.jobOutcomes)}
                            </Chip>
                          )}
                          {execution.jobSlotCount > 1 ? (
                            <span className="text-faint">shared by {execution.jobSlotCount} slots</span>
                          ) : null}
                          {mayControl && execution.isCurrent && isActiveRunStatus(execution.status) && !singleJobTaskIds.has(execution.taskId) ? (
                            <JobCancel jobId={execution.jobId} cancellation={jobCancel} />
                          ) : null}
                        </div>
                        <VoidTrialLinks trials={execution.voidTrials} />
                        <div className="mt-1 flex flex-wrap gap-2 text-[10.5px]">
                          <span>attempt {execution.attemptNumber}</span>
                          {execution.reasonCode === null ? null : (
                            <span>{execution.reasonCode.replaceAll("_", " ")}</span>
                          )}
                          {execution.predecessorJobId === null ? null : (
                            <span>
                              replaces {execution.predecessorJobId.slice(0, 8)}
                            </span>
                          )}
                        </div>
                        <div className="mt-1 grid gap-1 text-[10.5px] text-faint">
                          {execution.nextAttemptAt === null ? null : (
                            <span>
                              next attempt{" "}
                              <time
                                dateTime={execution.nextAttemptAt}
                                suppressHydrationWarning
                              >
                                {new Date(execution.nextAttemptAt).toLocaleString()}
                              </time>
                            </span>
                          )}
                          {execution.automaticRetryDecision === null ? null : (
                            <span>
                              automatic retry decision:{" "}
                              {execution.automaticRetryDecision}
                            </span>
                          )}
                          {execution.automaticRetryEvaluatedAt === null ? null : (
                            <span>
                              automatic retry evaluated{" "}
                              <time
                                dateTime={execution.automaticRetryEvaluatedAt}
                                suppressHydrationWarning
                              >
                                {new Date(
                                  execution.automaticRetryEvaluatedAt,
                                ).toLocaleString()}
                              </time>
                            </span>
                          )}
                          {execution.automaticRetryError === null ? null : (
                            <span className="text-err">
                              automatic retry error:{" "}
                              <CreditRefusalText text={execution.automaticRetryError} />
                            </span>
                          )}
                        </div>
                      </li>
                    ))}
                  </ul></FourRowScroll></div>
                  {shownLineage.total > shownLineage.limit ? (
                    <div className="mt-2 flex items-center justify-end gap-2 text-[10.5px]">
                      <span>
                        page {lineagePageIndex + 1} · {shownLineage.total} retained executions
                      </span>
                      <button
                        type="button"
                        disabled={lineagePageIndex === 0}
                        onClick={() => setLineagePageIndex(lineagePageIndex - 1)}
                        className="rounded border border-border px-2 py-1 disabled:opacity-40"
                      >
                        Previous lineage
                      </button>
                      <button
                        type="button"
                        disabled={shownLineage.nextCursor === null}
                        onClick={() => {
                          const nextCursor = shownLineage.nextCursor;
                          if (nextCursor === undefined || nextCursor === null) return;
                          setLineageCursors([
                            ...lineageCursors.slice(0, lineagePageIndex + 1),
                            nextCursor,
                          ]);
                          setLineagePageIndex(lineagePageIndex + 1);
                        }}
                        className="rounded border border-border px-2 py-1 disabled:opacity-40"
                      >
                        Next lineage
                      </button>
                    </div>
                  ) : null}
                </>
              )}
            </div>
            ) : null}
          </div>
        </td>
      </tr>
    </>
  );
}

/** One operator retry's counts, with each refusal in its own words under them. */
function OperatorRetryResult({ result }: { result: RunGroupOperatorRetryResult }) {
  return (
    <span
      role={result.createdCount === 0 ? "alert" : "status"}
      className={result.createdCount === 0 ? "text-err" : "text-ok"}
    >
      {result.affectedCount} affected · {result.createdCount} created · {result.skippedCount} skipped
      {skippedReasonText(result.skippedReasons)}
      {result.replayed ? " · idempotent replay" : ""}
      {Object.entries(result.skippedDetails).map(([detail, count]) => (
        <span key={detail} className="block break-words">
          {count} × <CreditRefusalText text={detail} />
        </span>
      ))}
    </span>
  );
}

/** 458: API refusal codes in words; an unlisted reason shows as the API wrote it. */
const SKIPPED_REASON_LABELS: Readonly<Record<string, string>> = {
  retry_count_exhausted: "out of retries",
  schedule_window_exceeded: "past the retry window",
  replacement_limit: "over the replacement limit",
  credential_unavailable: "credential unavailable",
  refused: "refused by the platform",
};

function skippedReasonText(reasons: Readonly<Record<string, number>>): string {
  const parts = Object.entries(reasons).map(
    ([reason, count]) => `${count} ${SKIPPED_REASON_LABELS[reason] ?? reason}`,
  );
  return parts.length > 0 ? `: ${parts.join(", ")}` : "";
}

/** Exact on the API's decimal string: a float would round 1.000000000001 down. */
function roundUpToCents(usd: string): string {
  const match = /^(\d+)(?:\.(\d*))?$/.exec(usd.trim());
  if (!match) return "0";
  const fraction = (match[2] ?? "").padEnd(2, "0");
  const remainder = /[1-9]/.test(fraction.slice(2)) ? BigInt(1) : BigInt(0);
  const cents = BigInt(match[1] ?? "0") * BigInt(100) + BigInt(fraction.slice(0, 2)) + remainder;
  if (cents === BigInt(0)) return "0";
  const text = cents.toString().padStart(3, "0");
  return `${text.slice(0, -2)}.${text.slice(-2)}`;
}

/** Running children whose agent is actually executing (not placing, acquiring
 * capacity, booting, or grading). */
function activeAgentCount(group: RunGroup): number {
  const runningCount = group.progress.runningCount ?? 0;
  const placingCount = group.progress.placingCount ?? 0;
  const acquiringCapacityCount = group.progress.acquiringCapacityCount ?? 0;
  const bootingCount = group.progress.bootingCount ?? 0;
  const gradingCount = group.progress.gradingCount ?? 0;
  // Per-execution agent count when the API sends phase counts (428).
  if (phaseProgressLine(group.progress) !== null) return group.progress.agentRunningCount ?? 0;
  return Math.max(
    0,
    runningCount - placingCount - acquiringCapacityCount - bootingCount - gradingCount,
  );
}

/** 428: "agents: 7 running · graders: 2 booting, 5 acquiring capacity", so a
 *  grader VM's own placement never reads as the group looping backward. */
function phaseProgressLine(progress: RunGroupProgress): string | null {
  const agentParts = [
    (progress.agentPlacingCount ?? 0) > 0 ? `${progress.agentPlacingCount} placing` : null,
    (progress.agentBootingCount ?? 0) > 0 ? `${progress.agentBootingCount} booting` : null,
    (progress.agentAcquiringCapacityCount ?? 0) > 0
      ? `${progress.agentAcquiringCapacityCount} acquiring capacity`
      : null,
    (progress.agentRunningCount ?? 0) > 0 ? `${progress.agentRunningCount} running` : null,
  ].filter((part): part is string => part !== null);
  const graderParts = [
    (progress.graderPlacingCount ?? 0) > 0 ? `${progress.graderPlacingCount} placing` : null,
    (progress.graderBootingCount ?? 0) > 0 ? `${progress.graderBootingCount} booting` : null,
    (progress.graderAcquiringCapacityCount ?? 0) > 0
      ? `${progress.graderAcquiringCapacityCount} acquiring capacity`
      : null,
    (progress.graderRunningCount ?? 0) > 0 ? `${progress.graderRunningCount} grading` : null,
  ].filter((part): part is string => part !== null);
  const segments = [
    agentParts.length > 0 ? `agents: ${agentParts.join(", ")}` : null,
    graderParts.length > 0 ? `graders: ${graderParts.join(", ")}` : null,
  ].filter((segment): segment is string => segment !== null);
  return segments.length > 0 ? segments.join(" · ") : null;
}

const CHILD_STATUS_TONE: Readonly<Record<RunStatus, ChipProps["tone"]>> = {
  pending: "neutral",
  running: "accent",
  succeeded: "ok",
  failed: "err",
  cancelled: "warn",
};

/** The group's one status chip: paused until resumed, else its busiest stage or end state. */
function groupSummary(group: RunGroup): {
  label: string;
  tone: ChipProps["tone"];
} {
  if (!group.trialDataVisible) return { label: "—", tone: "neutral" };
  // A pause also holds retries the list cannot count, so it shows until resumed.
  if (group.pausedAt && !group.cancelRequestedAt) return { label: "paused", tone: "warn" };
  if ((group.progress.runningCount ?? 0) > 0) {
    if (activeAgentCount(group) > 0) return { label: "running", tone: STAGE_TONE.running };
    if ((group.progress.gradingCount ?? 0) > 0) return { label: "grading", tone: STAGE_TONE.grading };
    if ((group.progress.bootingCount ?? 0) > 0) return { label: "booting", tone: STAGE_TONE.booting };
    if ((group.progress.acquiringCapacityCount ?? 0) > 0)
      return { label: "acquiring capacity", tone: STAGE_TONE.acquiring_capacity };
    return { label: "placing", tone: STAGE_TONE.placing };
  }
  if ((group.progress.queuedCount ?? 0) > 0) return { label: "queued", tone: "neutral" };
  if ((group.progress.failedCount ?? 0) > 0) return { label: "failed", tone: "err" };
  if ((group.progress.cancelledCount ?? 0) > 0) return { label: "cancelled", tone: "warn" };
  return { label: "complete", tone: "ok" };
}

//: Mirrors ge_core.gcp_batch.placement.UNKNOWN_METRIC (fobcR): a transient
//: capacity read, never a real GCP quota name to link out to.
const UNKNOWN_METRIC = "UNKNOWN";

// A stock-out is not a quota to raise: it replaces the quota label and its link.
function stockoutLabel(stockout: NonNullable<RunGroup["stockout"]>): string {
  const prefix = `${stockout.region}-`;
  const zones = stockout.zones
    .map((zone, i) => (i > 0 && zone.startsWith(prefix) ? `-${zone.slice(prefix.length)}` : zone))
    .join(", ");
  const seen = formatViewerTime(stockout.lastSeenAt);
  return (
    `no ${stockout.machineType} stock in ${zones} (last seen ${seen}); ` +
    "placing elsewhere when a region has room"
  );
}

function quotaPacedLabel(quotaPaced: NonNullable<RunGroup["quotaPaced"]>): string {
  // fo2lq/frvN4: a null metric with no wave means no candidate fits one VM; the
  // cause may be stock or differing quotas, so keep the label generic.
  if (quotaPaced.metric == null && quotaPaced.waveSize === 0) {
    return "capacity unavailable (no candidate fits one VM)";
  }
  // frvN0: the wave is what the last quota snapshot could admit, not a launch limit.
  const base = `quota fits ${quotaPaced.waveSize} of ${quotaPaced.groupSize} (last snapshot`;
  if (!quotaPaced.metric || quotaPaced.metric === UNKNOWN_METRIC) {
    return quotaPaced.metric === UNKNOWN_METRIC ? `${base}; checking capacity)` : `${base})`;
  }
  // Agent placement refreshes this snapshot and grader placement does not, so label it.
  const inUse = quotaPaced.limit - quotaPaced.headroom;
  const waiting = Math.max(0, quotaPaced.groupSize - quotaPaced.waveSize);
  return (
    `quota-paced by ${quotaPaced.metric} (last snapshot: ${inUse}/${quotaPaced.limit} in use, ` +
    `${waiting} VM${waiting === 1 ? "" : "s"} waiting); raise the quota`
  );
}

/** True for null or undefined, as an optional wire field may be either. */
function isNil(value: unknown): value is null | undefined {
  return value === null || value === undefined;
}
