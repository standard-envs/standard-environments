"use client";

import type { ReactNode } from "react";
import { accessFailure } from "@/lib/benchmark-query";
import { effortLabel } from "@/lib/effort-label";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import { LeaderboardTable, Evidence, modelLabel } from "@/components/leaderboard-table";
import { LeaderboardGrouping } from "@/components/leaderboard-model-groups";
import { TeamFacetBar, mergeWorkflows, workflowGrouping } from "@/components/team-analytics/team-facet-bar";
import { TeamRosterDisclosure } from "@/components/team-analytics/team-roster-disclosure";
import { comparisonCompetitor, stepScore } from "@/components/team-analytics/workflow-table";
import { leaderboardCoveredUsageLine, leaderboardRoundUsageCells } from "@/lib/leaderboard-usage";

import Link from "next/link";

import { ComparisonScope, useLeaderboardComparison } from "@/components/leaderboard-group-bar";
import { RowRoundProgress, incompleteRowRounds } from "@/components/round-completion";
import { ScoresStatus } from "@/components/scores-status";
import { useLeaderboardSort } from "@/lib/leaderboard-sort";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { useClearWorkflowScope, useWorkflowScope } from "@/lib/workflow-scope-url";

/** Rank configurations by fractional mean score over complete benchmark rounds. */
function StandardBenchmarkLeaderboard({ benchmarkId, devUserId, canEdit = true, canLaunch = canEdit, canConvert = false, keepComparisonFocus = false, onCreateModelGroup }: {
  benchmarkId: string;
  devUserId: string;
  canEdit?: boolean;
  /** Completing a round launches runs: Edit access, or a published benchmark. */
  canLaunch?: boolean;
  /** A published benchmark this viewer may run, whose rounds may become campaigns. */
  canConvert?: boolean;
  keepComparisonFocus?: boolean;
  onCreateModelGroup?: () => void;
}) {
  const { sort, setSort } = useLeaderboardSort();
  const scope = useWorkflowScope();
  const { groupBy } = scope;
  const { settings, query, filters, groupsQuery, retry, refreshList, selectedGroup, groupId, partitionId, effectiveGroupId, chooseComparison, revision, setRevision, offset, setOffset, navigationRestored, live, pageRefused, summaryRefused } = useLeaderboardComparison({ benchmarkId, devUserId, canEdit, sort, filters: scope.filters, keepComparisonFocus, onCreateModelGroup });
  const refused = pageRefused || summaryRefused || accessFailure(query.error);
  const withdrawn = refused || (!query.data && live.freshAfter > 0 && Number.isFinite(live.freshAfter));
  useClearWorkflowScope(devUserId, { refused, removedAt: live.freshAfter, hasReplacement: !!query.data });
  const data = query.data;
  const workflows = mergeWorkflows(data?.workflows, groupsQuery.data?.workflows);
  const groupingField = workflowGrouping(workflows, groupBy).value;
  const emptyMessage = filters ? "No completed configurations match these filters." : "No configuration has completed every task for this revision yet.";
  const step = filters?.step && workflows?.steps.includes(filters.step) ? filters.step : undefined;
  const toolbar = !withdrawn && <TeamFacetBar scope={{ ...scope, filters }} workflows={workflows} rows={data ? [...data.items, ...data.incomplete].map(comparisonCompetitor) : []} />;
  const view = queryView(query, { keepsData: (error) => !accessFailure(error) });
  // A `source_unavailable` answer is the page's view, its notice and revision picker, so it marks;
  // leaving it unmarked would time the viewer's later revision pick, not the page.
  useMarkContent(navigationRestored && view === "content" && !query.data?.building);
  if (!navigationRestored || query.isPending) return <section aria-label="Overall leaderboard" className="space-y-4 p-4">{settings}{toolbar}<p className="text-muted">Loading leaderboard…</p></section>;
  if (query.isError && (!query.data || accessFailure(query.error))) {
    return (
      <section aria-label="Overall leaderboard" className="space-y-4 p-4">
        {settings}
        <p role="alert">Could not load leaderboard: {query.error.message}</p>
        {/* A removed group's recovery is in the group bar above. */}
        {!(groupId !== null && groupsQuery.data && !selectedGroup) && partitionId !== null && <button onClick={/** Recover a removed partition within the selected group. */ () => chooseComparison(effectiveGroupId)}>Show available partitions</button>}
        <button onClick={/** Retry the read responsible for the displayed error. */ () => void retry()}>Try again</button>
        {revision !== null || offset > 0 ? (
          <button className="ml-4" onClick={/** Return to the current revision and first page. */ () => { setRevision(null); setOffset(0); }}>Show current revision</button>
        ) : null}
      </section>
    );
  }
  if (!data) return null;
  // A disabled button drops focus, so paging stays enabled while placeholder rows show the prior page's total.
  const settled = !query.isPlaceholderData;
  if (data.building) return <section aria-label="Overall leaderboard" className="space-y-4 p-4">{settings}{(filters || groupBy) && toolbar}<p role="status">{BUILDING_PAGE}</p></section>;

  return (
    <section aria-label="Overall leaderboard" aria-busy={query.isPlaceholderData} className={`space-y-4 p-4${query.isPlaceholderData ? " opacity-60" : ""}`}>
      {settings}
      {toolbar}
      <BenchmarkFreshness query={query} alsoRefresh={refreshList} />
      <ComparisonScope data={data} partitionId={partitionId} effectiveGroupId={effectiveGroupId} chooseComparison={chooseComparison} />
      {data.revisions.length > 0 && <label>
        Benchmark revision{" "}
        <select
          aria-label="Benchmark revision"
          value={revision ?? data.revision}
          onChange={/** Select a retained revision and reset its page. */ (event) => { setRevision(data.revisions.find(/** Match the selected revision to its current marker. */ (item) => item.digest === event.target.value)?.current ? null : event.target.value); setOffset(0); }}
        >
          {data.revisions.map(/** Render the retained revision choices. */ (item) => (
            <option key={item.digest} value={item.digest}>
              {item.current ? "Current" : "Historical"} · {item.digest.slice(7, 19)} · {item.task_count} tasks
            </option>
          ))}
        </select>
      </label>}
      <p className="text-sm">Task versions: {selectedGroup && !selectedGroup.legacy ? `v${selectedGroup.task_version_from}–v${selectedGroup.task_version_to} · ${selectedGroup.task_versions === "combine" ? "Combined" : "Separate version sets"}` : data.ignore_task_versions ? "Any version" : "Exact versions"}</p>
      <p className="text-sm text-muted">
        Ranked by mean score across complete rounds. Each round includes every selected task under the group’s comparison rules.
        {" "}{selectedGroup && !selectedGroup.legacy ? "Runs aggregate into one row per model and reasoning setting." : "Model, reasoning and other frozen settings remain distinct."}
        {" "}Tokens, completion time and cost are means per complete round, so rows with more rounds compare evenly.
        {" "}Pass@k estimates the chance of a solved run in k attempts from every attempt at each task (reward 1.0, or the dataset&apos;s own pass measure); fractional grades remain unchanged in the mean.
      </p>
      <ScoresStatus updating={data.scores_updating ?? false} stale={data.scores_stale ?? false} />
      {data.computed_at ? <p className="text-sm text-muted">Calculated {new Date(data.computed_at).toLocaleString()}</p> : null}
      {data.unresolved_group_ids.length > 0 ? (
        <details className="text-sm text-muted">
          <summary>{data.unresolved_group_ids.length} historical runs have no verifiable full benchmark revision and are excluded.</summary>
          {data.unresolved_group_ids.map(/** Link unresolved groups to their retained run evidence. */ (id) => (
            <p key={id}><Link className="underline" href={`/benchmarks/custom/${benchmarkId}?view=runs&group=${id}`}>{id}</Link></p>
          ))}
        </details>
      ) : null}
      {data.source_unavailable ? (
        <p role="alert">The saved task source is unavailable. Choose a historical revision to view retained results, or select another source in Leaderboard settings if this benchmark is not archived.</p>
      ) : data.total === 0 ? (
        <p>{emptyMessage}</p>
      ) : (
        <LeaderboardTable key={devUserId} rows={data.items} benchmarkId={benchmarkId} offset={offset} sort={sort} setSort={setSort}
          filters={filters} groupBy={groupingField} step={step} />
      )}
      {data.total > data.limit || offset > 0 ? (
        <nav aria-label="Leaderboard pages">
          <button disabled={offset === 0} onClick={/** Load the preceding leaderboard page. */ () => setOffset(Math.max(0, offset - data.limit))}>Previous</button>
          {" "}<span>{data.items.length ? `${offset + 1}–${Math.min(offset + data.limit, data.total)} of ${data.total}` : `No results on this page · ${data.total} total`}</span>{" "}
          <button disabled={settled && offset + data.limit >= data.total} onClick={/** Load the next leaderboard page once the shown one has settled. */ () => { if (settled) setOffset(offset + data.limit); }}>Next</button>
        </nav>
      ) : null}
      {data.incomplete.length > 0 ? (
        <div>
          <h3>In progress · unranked</h3>
          {data.incomplete.map(/** Render an incomplete configuration, its coverage and its figures so far. */ (row) => {
            let competitor: ReactNode = null;
            if (!row.team) {
              competitor = row.competitor_kind === "unresolved" ? "Unresolved · " : <>{modelLabel(row.configuration)} · {row.configuration.harness} / {row.configuration.harnessVersion}{" · "}{effortLabel(row.configuration)} · </>;
            }
            return <div key={row.configuration_id} className="my-3 font-mono text-xs">
              <p className={row.unfinished ? "text-muted" : undefined}>
                {competitor}
                {row.covered_tasks}/{row.task_count} tasks
                {row.mean_score != null ? ` · mean ${row.mean_score.toFixed(4)}` : ""}
                {step ? ` · ${step} ${stepScore(row.step_scores, step)}` : ""}
                {row.pass_at_k["1"] != null ? ` · pass@1 ${(100 * row.pass_at_k["1"]).toFixed(2)}%` : ""}
              </p>
              {row.team && <TeamRosterDisclosure key={devUserId} team={row.team} />}
              {leaderboardCoveredUsageLine(row, row.usage) ? <p className={row.unfinished ? "text-muted" : undefined} title={leaderboardRoundUsageCells(row, row.usage).title}>{leaderboardCoveredUsageLine(row, row.usage)}</p> : null}
              <Evidence row={row} benchmarkId={benchmarkId} offset={offset} sort={sort} filters={filters} />
            </div>;
          })}
        </div>
      ) : null}
      {/* Only the current revision is completed: a new run joins it, never a historical one. */}
      {revision === null && !data.source_unavailable ? (
        <RowRoundProgress
          // Keyed by comparison, so a held round never carries over to another group or partition.
          key={JSON.stringify([data.group_id ?? null, data.partition_id ?? null])}
          rounds={incompleteRowRounds([...data.items, ...data.incomplete], /** The Standard round this row completes, under the shown group and partition. */ (row, roundNumber) => ({
            kind: "standard",
            benchmarkId,
            configurationId: row.configuration_id,
            roundNumber,
            groupId: data.group_id ?? null,
            partitionId: data.partition_id ?? null,
          }))}
          runsHref={/** The benchmark's Runs view opened on a launched group. */ (groupId) => `/benchmarks/custom/${benchmarkId}?view=runs&group=${groupId}`}
          canLaunch={canLaunch}
          convertible={canConvert}
        />
      ) : null}
    </section>
  );
}

/** Keep Standard behavior intact while offering a separately saved model leaderboard. */
export function CustomBenchmarkLeaderboard({ canConvert, ...props }: { benchmarkId: string; devUserId: string; canEdit?: boolean; canLaunch?: boolean; canConvert?: boolean; keepComparisonFocus?: boolean }) {
  return <LeaderboardGrouping {...props} canConvert={canConvert} standard={/** Draw Standard, whose group bar offers a new model group. */ (onCreateModelGroup) => <StandardBenchmarkLeaderboard {...props} canConvert={canConvert} onCreateModelGroup={onCreateModelGroup} />} />;
}
