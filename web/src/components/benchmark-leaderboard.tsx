"use client";

import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { LeaderboardColumns, useLeaderboardColumns } from "@/components/leaderboard-columns";
import { LeaderboardGrouping } from "@/components/leaderboard-model-groups";
import { TeamFacetBar, mergeWorkflows, workflowGrouping } from "@/components/team-analytics/team-facet-bar";
import { TeamRosterDisclosure } from "@/components/team-analytics/team-roster-disclosure";
import { heightWithGroupHeading, roundCompetitor, stepScore, WorkflowTableRows } from "@/components/team-analytics/workflow-table";
import { effortLabel } from "@/lib/effort-label";

import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import { accessFailure, useBenchmarkQuery } from "@/lib/benchmark-query";
import { GROUP_OWNERS, groupScopes } from "@/data/leaderboard-group-owners";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useClearWorkflowScope, useLeaderboardStepFilters, useRememberLeaderboardSteps, useWorkflowScope } from "@/lib/workflow-scope-url";
import { useQueryScopeAccessRefused } from "@/lib/zero-revocation-gate";
import type { FacetFilters } from "@/lib/leaderboard-facets";

import { configurationModelLabel, displayModelName } from "@/lib/self-hosted";
import { leaderboardRetainedCostLabel } from "@/lib/retained-metrics";

import Link from "next/link";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

import { Button, buttonVariants } from "@/components/ui/button";
import { FourRowScroll } from "@/components/four-row-scroll";
import { AnalyzeButton } from "@/components/analyze-control";
import { IncompleteRoundProgress, heldRound, progressActionKey } from "@/components/round-completion";
import { type DatasetLeaderboardProgress, type RoundJudge } from "@/data/dataset-client";
import { useDatasetLeaderboard } from "@/data/hooks";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { formatSeconds, formatViewerDate } from "@/lib/utils";

import { frozenSuffix, judgesText, optionsText } from "@/lib/leaderboard-format";
import { ScoresStatus } from "@/components/scores-status";

/** Let dataset setup editability govern personal settings; public edits still require an admin. */
export function BenchmarkLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  return (
    <div className="border-t border-border-soft px-5 py-4 font-mono text-[11px]">
      <p className="mb-3 text-faint">
        Each completed round uses one score per task and ranks by its mean score.
      </p>
      <LeaderboardGrouping benchmarkId={datasetId} devUserId={identity.userId} ownerKind="dataset" isAdmin={capabilitiesFor(identity).isAdmin} standard={<CompleteSnapshotLeaderboard datasetId={datasetId} />} />
    </div>
  );
}

/** The incomplete round the leaderboard shows, at its place among the incomplete rounds. */
interface ShownRound {
  readonly progress: DatasetLeaderboardProgress;
  readonly offset: number;
  readonly total: number;
}

/** The round and read scope an active completion uses until it releases them. */
interface HeldRound extends ShownRound {
  readonly scope: string;
  readonly filters?: FacetFilters;
}

const COLUMNS = ["Mean score", "Model", "Harness", "Reasoning", "Judge", "Options", "Round", "Contributors", "Attempts", "Evidence", "Cost", "Runtime", "Completed", "Analysis"] as const;

/** Show full judge details without changing the table's row heights. */
function JudgeLabel({ judges }: { judges: readonly RoundJudge[] }) {
  const [position, setPosition] = useState<DOMRect | null>(null);
  useEffect(() => {
    if (!position) return;
    /** Dismiss the overlay when its anchor moves. */
    const dismiss = () => setPosition(null);
    window.addEventListener("scroll", dismiss, true);
    window.addEventListener("resize", dismiss);
    return () => { window.removeEventListener("scroll", dismiss, true); window.removeEventListener("resize", dismiss); };
  }, [position]);
  const full = judgesText(judges);
  return <>
    <span className="inline-block" tabIndex={0} aria-label={full}
      onFocus={(event) => setPosition(event.currentTarget.getBoundingClientRect())}
      onMouseEnter={(event) => setPosition(event.currentTarget.getBoundingClientRect())}
      onBlur={(event) => { if (!event.currentTarget.matches(":hover")) setPosition(null); }}
      onMouseLeave={(event) => { if (document.activeElement !== event.currentTarget) setPosition(null); }}>
      <span className="block max-w-44 truncate">{judges.map((judge) => displayModelName(judge.model)).join(", ") || "—"}</span>
    </span>
    {position && createPortal(<span role="tooltip" className="pointer-events-none fixed z-50 whitespace-normal break-words rounded border border-border bg-panel p-2 text-text shadow-lg"
      style={{ maxWidth: Math.min(320, window.innerWidth), left: Math.max(0, Math.min(position.left, window.innerWidth - Math.min(320, window.innerWidth))), ...(position.bottom < window.innerHeight / 2 ? { top: position.bottom } : { bottom: window.innerHeight - position.top }) }}>{full}</span>, document.body)}
  </>;
}

/** A Library benchmark's completed rounds and its incomplete-round card, which keeps a held round wherever a re-read puts it. */
function CompleteSnapshotLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  const scope = useWorkflowScope();
  const { groupBy } = scope;
  const ownerScope = JSON.stringify([identity.userId, datasetId]);
  const { hidden, toggle } = useLeaderboardColumns<(typeof COLUMNS)[number]>();
  const canAnalyze = capabilitiesFor(identity).canWrite;
  const [incompleteOffset, setIncompleteOffset] = useState(0);
  const [missingOffset, setMissingOffset] = useState(0);
  const [incompleteRoundKey, setIncompleteRoundKey] = useState<string | null>(null);
  // The round a Complete-round action holds; reads send its key, so a reorder still finds it.
  const [heldCopy, hold] = useState<HeldRound | null>(null);
  const activeHold = heldCopy?.scope === ownerScope ? heldCopy : null;
  const [applied, rememberSteps] = useLeaderboardStepFilters(scope.filters, ownerScope);
  const filters = activeHold ? activeHold.filters : applied;
  const filterKey = JSON.stringify([ownerScope, filters]);
  const [priorFilter, setPriorFilter] = useState(filterKey);
  if (priorFilter !== filterKey) {
    setPriorFilter(filterKey);
    setIncompleteOffset(0);
    setMissingOffset(0);
    setIncompleteRoundKey(null);
    hold(null);
  }
  const pagedWhileHeld = useRef(false);
  const missingPageSize = 20;
  const leaderboard = useDatasetLeaderboard(datasetId, identity.userId, true, {
    limit: 500,
    offset: 0,
    incompleteOffset,
    missingLimit: missingPageSize,
    missingOffset,
    ...(filters && { filters }),
    ...(activeHold?.progress.roundKey ? { heldRound: activeHold.progress.roundKey } : {}),
  }, true);
  const page = leaderboard.data;
  const owner = GROUP_OWNERS.dataset;
  const summaryKey = groupScopes.summary(owner.key(identity.userId, datasetId));
  const fromZero = "fromZero" in leaderboard;
  const summary = useBenchmarkQuery({ queryKey: summaryKey, enabled: fromZero,
    queryFn: ({ signal }) => owner.summary(datasetId, signal), refetchOnWindowFocus: false });
  useLiveSubjects([fromZero && liveSubject.comparisonDefinition(datasetId),
    fromZero && liveSubject.comparisonDefinition(datasetId, identity.userId)], summaryKey);
  const summaryRefused = useQueryScopeAccessRefused(summaryKey);
  const refused = accessFailure(leaderboard.error) || (fromZero && (summaryRefused || accessFailure(summary.error)));
  const removedAt = "withdrawnAt" in leaderboard ? leaderboard.withdrawnAt : undefined;
  const withdrawn = refused || removedAt !== undefined;
  useClearWorkflowScope(identity.userId, { refused, removedAt, hasReplacement: !!page });
  useRememberLeaderboardSteps(rememberSteps, leaderboard, withdrawn);
  if (withdrawn && activeHold) hold(null);
  const workflows = mergeWorkflows(page?.workflows, fromZero && !summaryRefused ? summary.data?.workflows : undefined);
  const step = filters?.step && workflows?.steps.includes(filters.step) ? filters.step : undefined;
  const toolbar = !withdrawn && <fieldset disabled={!!activeHold} className="m-0 min-w-0 border-0 p-0">
    <TeamFacetBar scope={{ ...scope, filters }} workflows={workflows} rows={page?.items.map(roundCompetitor) ?? []} />
  </fieldset>;
  // The board is on screen once its read answered, not while it loads, builds or shows an access failure.
  useMarkContent(queryView(leaderboard, { keepsData: (error) => !accessFailure(error) }) === "content" && !!page && !page.building);
  const live: ShownRound[] = page?.nearestIncompleteRound
    ? [{ progress: page.nearestIncompleteRound, offset: page.incompleteRoundOffset, total: page.incompleteRoundTotal }]
    : [];
  const held = heldRound(live, activeHold, (entry) => progressActionKey(entry.progress, entry.offset));
  const heldGone = held !== null && held.index < 0;
  const shownRound = held?.round ?? live[0];
  const shownOffset = (heldGone ? activeHold?.offset : shownRound?.offset) ?? 0;
  // Review finding (keyless round) shown invalid: this round comes from `progress_read`, which always sets
  // `round_key` (test_stored_dataset_leaderboard_read.py); only the group plan's progress is keyless.
  const returnedRoundKey = page?.nearestIncompleteRound
    ? progressActionKey(page.nearestIncompleteRound, page.incompleteRoundOffset)
    : null;
  // A wake that moves the held round updates heldCopy's offset, so Next and Cancel land where it was;
  // done while rendering, not in an effect, so it commits once and never paints a stale offset.
  if (
    page
    && held
    && !heldGone
    && activeHold
    && shownRound
    && !leaderboard.progressPending
    && !leaderboard.progressPlaceholder
    && !leaderboard.progressError
    && shownRound.offset !== activeHold.offset
  ) {
    hold({ ...activeHold, ...shownRound });
  }
  // Skipped while a round is held, and after release until the unheld page's own read answers,
  // since the held page in its place carries the held round's offset.
  if (page && !held && !leaderboard.progressPending && !leaderboard.progressPlaceholder && !leaderboard.progressError) {
    const offsetChanged = page.incompleteRoundOffset !== incompleteOffset;
    const roundChanged = incompleteRoundKey !== null && returnedRoundKey !== incompleteRoundKey;
    const progress = page.nearestIncompleteRound;
    const maxMissingOffset = progress && progress.missingTaskTotal > 0
      ? Math.floor((progress.missingTaskTotal - 1) / progress.missingTaskLimit)
        * progress.missingTaskLimit
      : 0;
    if (offsetChanged) setIncompleteOffset(page.incompleteRoundOffset);
    if (offsetChanged || roundChanged) setMissingOffset(0);
    else if (missingOffset > maxMissingOffset) setMissingOffset(maxMissingOffset);
    if (returnedRoundKey !== incompleteRoundKey) setIncompleteRoundKey(returnedRoundKey);
  }
  if (leaderboard.isPending) {
    return <>{toolbar}<p className="mb-4 py-3 text-faint">Loading leaderboard…</p></>;
  }
  if (leaderboard.error && (!page || accessFailure(leaderboard.error))) {
    return (
      <div className="mb-4 py-3">
        <p role="alert" className="text-err">{leaderboard.error.message}</p>
        <Button type="button" size="sm" className="mt-2" onClick={() => void leaderboard.refetch()}>Try again</Button>
      </div>
    );
  }
  if (!page) {
    return <p className="mb-4 py-3 text-faint">Leaderboard unavailable.</p>;
  }
  if (page.building) {
    return <>{(filters || groupBy) && toolbar}<p role="status" className="mb-4 py-3 text-faint">{BUILDING_PAGE}</p></>;
  }
  const shown = page.items.length;
  const visibleColumns = COLUMNS.filter((heading) => !hidden.has(heading));
  const showRank = workflows?.modes.includes("team");
  const groupingField = workflowGrouping(workflows, groupBy).value;
  const emptyMessage = filters ? "No completed rounds match these filters." : "No completed benchmark rounds yet.";
  return (
    <>
      {toolbar}
      <section aria-label="Completed benchmark rounds" className="mb-6">
      <h3 className="mb-2 text-faint">Completed benchmark rounds</h3>
      <BenchmarkFreshness query={leaderboard} />
      <ScoresStatus updating={page.scoresUpdating ?? false} stale={page.scoresStale ?? false} />
      {shown > 0 ? (
        <div>
          {/* Review finding (no paging past the bound) shown invalid: the snapshot endpoint bounds this list at
              1,000 rounds, and paging past it needs its own read path. */}
          {shown < page.total ? (
            <p className="mb-2 text-faint">
              Showing the top {shown.toLocaleString()} of {page.total.toLocaleString()} completed rounds inline.
            </p>
          ) : null}
          <LeaderboardColumns labels={COLUMNS} hidden={hidden} toggle={toggle} />
          {/* FourRowScroll observes the table, so roster changes in later row groups remeasure the viewport. */}
          <FourRowScroll label="Benchmark leaderboard rounds" rowSelector=":scope > table > tbody > tr:not(:has(> th[scope=rowgroup]))" rowHeight={heightWithGroupHeading}>
          <table aria-label="Benchmark leaderboard" className="w-full bg-[color:color-mix(in_oklab,var(--panel),gray_12%)] text-left">
            <thead className="sticky top-0 z-10 bg-[color:color-mix(in_oklab,var(--panel),gray_20%)] text-muted">
              <tr>
                {showRank && <th scope="col" className="px-2 py-1 font-normal">Rank</th>}
                {visibleColumns.map((heading) => (
                  <th key={heading} className="px-2 py-1 font-normal">{heading}</th>
                ))}
                {step && <th scope="col" className="px-2 py-1 font-normal">Step score · {step}</th>}
              </tr>
            </thead>
            <WorkflowTableRows rows={page.items} competitor={roundCompetitor} groupBy={groupingField} step={step}
              columnCount={visibleColumns.length + Number(!!step) + Number(!!showRank)} render={(row, index) => {
                // Tasks that reported cost, kept beside the label: a fully recorded total carries no "· partial",
                // so this suffix (like the time column's) is the only sign some tasks reported none.
                const costCoverage = `${row.costCoveredTasks}/${row.taskCount}`;
                const runtimeCoverage = `${row.runtimeCoveredTasks}/${row.taskCount}`;
                const extraAttempts = row.attemptCount - row.taskCount;
                const options = optionsText(row.configuration.agentOptions);
                let competitor: ReactNode;
                if (row.team) competitor = <TeamRosterDisclosure team={row.team} />;
                else if (row.competitorKind === "unresolved") competitor = "Unresolved";
                else competitor = <>
                  {configurationModelLabel(row.configuration.modelProvider, row.configuration.modelName)}
                  {row.configuration.modelQuantization ? ` · ${row.configuration.modelQuantization}` : ""}
                  {frozenSuffix(row.configuration)}
                </>;
                // With no analysis yet, the cell stays empty when Analyze is offered below and shows a dash otherwise.
                const noAnalysis = canAnalyze && row.roundId ? null : "—";
                return (
                  <tr key={`${identity.userId}:${row.roundId ?? `${row.configuration.digest}-${row.roundNumber}-${index}`}`} className="border-t border-border-soft" title={row.team ? undefined : row.configuration.digest}>
                    {showRank && <td className="px-2 py-2">{row.rank ?? (filters ? "—" : index + 1)}</td>}
                    {!hidden.has("Mean score") && <td className="px-2 py-2 text-ok">{row.score.toFixed(3)}</td>}
                    {!hidden.has("Model") && <td className="px-2 py-2">
                      {competitor}
                    </td>}
                    {!hidden.has("Harness") && <td className="px-2 py-2">{row.team ? "—" : `${row.configuration.harness} ${row.configuration.harnessVersion}`}</td>}
                    {!hidden.has("Reasoning") && <td className="px-2 py-2">{row.team ? "—" : effortLabel(row.configuration)}</td>}
                    {!hidden.has("Judge") && <td className="px-2 py-2">
                      <JudgeLabel judges={row.configuration.judges} />
                    </td>}
                    {!hidden.has("Options") && <td className="px-2 py-2">{options}</td>}
                    {!hidden.has("Round") && <td className="px-2 py-2" title="Recomputed from currently eligible trials">#{row.roundNumber}</td>}
                    {!hidden.has("Contributors") && <td className="px-2 py-2">{row.contributors.map((contributor) => contributor.name).join(", ") || "—"}</td>}
                    {!hidden.has("Attempts") && <td className="px-2 py-2">{extraAttempts > 0 ? `${row.attemptCount} (${extraAttempts} extra attempts)` : row.attemptCount}</td>}
                    {!hidden.has("Evidence") && <td className="px-2 py-2">
                      {row.importedTaskCount === 0 ? "attested" : `${row.importedTaskCount}/${row.taskCount} imported`}
                      {row.olderVersionTaskCount > 0 ? ` · ${row.olderVersionTaskCount}/${row.taskCount} on an older task version` : ""}
                    </td>}
                    {!hidden.has("Cost") && <td className="px-2 py-2" title={row.retainedMetrics?.pricing_basis ?? `${costCoverage} tasks reported cost`}>
                      {leaderboardRetainedCostLabel(row.costUsd, row.retainedMetrics)} · {costCoverage}
                    </td>}
                    {!hidden.has("Runtime") && <td className="px-2 py-2" title={`${runtimeCoverage} tasks reported runtime`}>
                      {formatSeconds(row.runtimeSeconds)} · {runtimeCoverage}
                    </td>}
                    {!hidden.has("Completed") && <td className="whitespace-nowrap px-2 py-2">{formatViewerDate(row.completedAt)}</td>}
                    {!hidden.has("Analysis") && <td className="whitespace-nowrap px-2 py-2">
                      {row.latestAnalysisId ? (
                        <Link className={buttonVariants({ size: "sm" })} href={`/benchmarks/analyses/${row.latestAnalysisId}`}>
                          View analysis
                        </Link>
                      ) : noAnalysis}
                      {/* Only contributors and admins may launch a round analysis. */}
                      {canAnalyze && row.roundId ? (
                        <AnalyzeButton target={{ kind: "round", roundId: row.roundId }} />
                      ) : null}
                    </td>}
                    {step && <td className="px-2 py-2">{stepScore(row.stepScores, step)}</td>}
                  </tr>
                );
              }} />
          </table>
          </FourRowScroll>
        </div>
      ) : (
        <p className="py-2 text-faint">{emptyMessage}</p>
      )}
      </section>
      {leaderboard.progressPending && <p role="status">Loading round progress…</p>}
      {leaderboard.progressError && <p role="status">Could not refresh round progress. <Button type="button" size="sm" onClick={() => void leaderboard.refreshProgress()}>Retry progress</Button></p>}
      {shownRound ? (
        <IncompleteRoundProgress
          key={identity.userId}
          datasetId={datasetId}
          progress={shownRound.progress}
          incompleteRoundTotal={heldGone ? page.incompleteRoundTotal : shownRound.total}
          incompleteRoundOffset={shownOffset}
          heldGone={heldGone}
          step={step}
          onIncompleteOffsetChange={(nextOffset) => {
            pagedWhileHeld.current = true;
            hold(null);
            setIncompleteOffset(nextOffset);
            setMissingOffset(0);
          }}
          onMissingOffsetChange={setMissingOffset}
          onBusyChange={(busy) => {
            if (busy) {
              pagedWhileHeld.current = false;
              hold({ ...shownRound, scope: ownerScope, filters });
              return;
            }
            const paged = pagedWhileHeld.current;
            pagedWhileHeld.current = false;
            if (!paged && heldGone && activeHold) {
              const targetOffset = Math.min(activeHold.offset, Math.max(0, page.incompleteRoundTotal - 1));
              if (targetOffset !== incompleteOffset) {
                setIncompleteOffset(targetOffset);
                setMissingOffset(0);
              }
            }
            hold(null);
          }}
        />
      ) : null}
    </>
  );
}
