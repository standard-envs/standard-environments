"use client";

import { accessFailure } from "@/lib/benchmark-cache/provider";
import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import { FourRowScroll } from "@/components/four-row-scroll";

import Link from "next/link";
import { taskPageHref } from "@/lib/task-links";

import { ComparisonScope, useLeaderboardComparison } from "@/components/leaderboard-group-bar";
import { leaderboardCostLabel, leaderboardDurationLabel, leaderboardTokenLabel, leaderboardUsageTitle } from "@/lib/leaderboard-usage";
import { frozenSuffix, judgesText, optionsText } from "@/lib/leaderboard-format";
import { type BenchmarkLeaderboardRow } from "@/data/custom-benchmark-leaderboard";
import { ScoresStatus } from "@/components/scores-status";
import { LEADERBOARD_SORT_COLUMNS, nextLeaderboardSort, useLeaderboardSort } from "@/lib/leaderboard-sort";

type Column = { id: string | null; label: string };

/** Each column's heading and the sort id the API knows it by; Details has none. */
function leaderboardColumns(ks: readonly string[]): Column[] {
  return [
    ...LEADERBOARD_SORT_COLUMNS,
    ...ks.map(/** Label each pass-at-k column. */ (k) => ({ id: `pass@${k}`, label: `pass@${k}` })),
    { id: null, label: "Details" },
  ];
}

/** A heading that cycles its column through descending, ascending and unsorted. */
function SortHeader({ column, sort, onSort }: { column: Column; sort: readonly string[]; onSort: (column: string) => void }) {
  if (column.id === null) return <th className="p-2">{column.label}</th>;
  const id = column.id;
  const priority = sort.findIndex(/** Find this column's place in the order. */ (item) => item.startsWith(`${id}:`));
  const descending = priority >= 0 && sort[priority].endsWith(":desc");
  const state = priority < 0 ? "" : `, sorted ${descending ? "descending" : "ascending"}${sort.length > 1 ? `, priority ${priority + 1}` : ""}`;
  return (
    <th className="p-2" aria-sort={priority === 0 ? (descending ? "descending" : "ascending") : "none"}>
      <button type="button" className="text-left hover:text-text" aria-label={`${column.label}${state}`}
        title={priority < 0 ? "Sort descending" : descending ? "Sort ascending" : "Remove this sort"} onClick={/** Advance this column's sort. */ () => onSort(id)}>
        {column.label}{priority >= 0 ? (descending ? " ↓" : " ↑") : ""}{priority >= 0 && sort.length > 1 ? <sup>{priority + 1}</sup> : null}
      </button>
    </th>
  );
}

/** The active order, each key removable on its own, and a reset to rank order. */
function SortBar({ sort, columns, setSort }: { sort: readonly string[]; columns: readonly Column[]; setSort: (next: readonly string[]) => void }) {
  if (!sort.length) return null;
  return (
    <div role="group" aria-label="Leaderboard sort" className="flex flex-wrap items-center gap-2 text-xs">
      <span className="text-muted">Sorted by</span>
      {sort.map(/** Render one sort key with its remove button. */ (item, index) => {
        const [id, direction] = item.split(":");
        const label = columns.find(/** Match the key to its heading. */ (column) => column.id === id)?.label ?? id;
        return (
          <span key={id} className="rounded border border-border-soft px-2 py-0.5">
            {index + 1}. {label} {direction === "desc" ? "↓" : "↑"}{" "}
            <button type="button" aria-label={`Remove ${label} sort`} onClick={/** Drop this key; later keys move up. */ () => setSort(sort.filter((other) => other !== item))}>×</button>
          </span>
        );
      })}
      <span className="text-muted">· Rank stays the mean-score rank.</span>
      <button type="button" onClick={/** Return to rank order. */ () => setSort([])}>Clear sort</button>
    </div>
  );
}

/** Show the model and its uniform or mixed execution-setting labels. */
function modelLabel(configuration: BenchmarkLeaderboardRow["configuration"]) {
  const quantization = configuration.modelQuantization ? ` · ${configuration.modelQuantization}` : "";
  return `${configuration.modelName}${quantization}${frozenSuffix(configuration)}`;
}

/** Inspect the exact settings and task grades behind one ranked configuration. */
function Evidence({ row, benchmarkId }: { row: BenchmarkLeaderboardRow; benchmarkId: string }) {
  return (
    <details>
      <summary className="cursor-pointer text-accent">Details</summary>
      <p className="my-2 whitespace-normal">
        Provider: {row.configuration.modelProvider} · {optionsText(row.configuration.agentOptions)} · Judges: {judgesText(row.configuration.judges)}
      </p>
      {row.original_configurations.length > 1 && <p className="my-2 whitespace-normal">Execution settings vary across contributing runs. Original configurations retain each variant.</p>}
      {row.original_configurations.length > 0 && <details><summary>Original configurations ({row.original_configurations.length})</summary><pre className="whitespace-pre-wrap">{JSON.stringify(row.original_configurations, null, 2)}</pre></details>}
      {row.usage && row.usage.rounds > 0 && <div className="my-2 whitespace-normal" title={leaderboardUsageTitle(row.usage)}>
        <p>Per round: input tokens {leaderboardTokenLabel(row.usage.per_round?.input_tokens, row.usage.input_covered_attempts, row.usage.scored_attempts)} · output tokens {leaderboardTokenLabel(row.usage.per_round?.output_tokens, row.usage.output_covered_attempts, row.usage.scored_attempts)} · cached input {leaderboardTokenLabel(row.usage.per_round?.cached_input_tokens, row.usage.cached_input_covered_attempts, row.usage.scored_attempts)} (included in input)</p>
        <p>Average trial completion: {leaderboardDurationLabel(row.usage.average_completion_seconds, row.usage.completion_duration_covered_attempts, row.usage.scored_attempts)} · {row.usage.completion_duration_covered_attempts}/{row.usage.scored_attempts} attempts. Includes setup and grading; excludes queue time and earlier retries.</p>
        <p>Means per complete round over {row.usage.rounds} {row.usage.rounds === 1 ? "round" : "rounds"}. Across all {row.usage.scored_attempts} scored attempts, including underlying agent retries: {leaderboardTokenLabel(row.usage.total_tokens, row.usage.total_tokens_covered_attempts, row.usage.scored_attempts)} tokens · {leaderboardCostLabel(row.usage, row.usage.cost_usd)}. Total tokens = input + output.</p>
        <p>{row.usage.retained_metrics?.pricing_basis}</p>
      </div>}
      <p className="my-2 break-all">Configuration: {row.configuration_id}</p>
      <FourRowScroll label={`Task grades by round for ${row.configuration_id.slice(7, 19)}`}>
      <table className="w-full text-left">
        <caption className="text-left">Task grades by round</caption>
        <thead><tr><th>Task</th><th>Round</th><th>Grade</th><th>Completion</th><th>Evidence</th></tr></thead>
        <tbody>
          {row.evidence.map(/** Render the original task grade and its evidence links. */ (item) => (
            <tr key={item.trial_id}>
              <td><Link href={taskPageHref(item.task_id)}>{item.task_name}</Link>{item.task_version != null && <span> · v{item.task_version}</span>}{item.task_digest && <span className="block text-faint">{item.task_digest.slice(7, 19)}</span>}</td>
              <td>{item.round_number}{!item.included ? " (in progress)" : ""}</td>
              <td>{item.score.toFixed(4)}<small className="block text-faint">{item.machine_result_role === "execution_integrity" ? "Execution integrity" : "Machine result"}</small></td>
              <td>{leaderboardDurationLabel(item.completion_seconds, item.completion_seconds === null ? 0 : 1, 1)}</td>
              <td>
                <Link className="underline" href={`/benchmarks/custom/${benchmarkId}?view=runs&group=${item.group_id}`}>Run</Link>
                {" · "}<Link className="underline" href={`/trials/${item.trial_id}`}>Trial</Link>
                {item.configuration_id && <span className="block text-faint">Config {item.configuration_id.slice(7, 19)}</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      </FourRowScroll>
    </details>
  );
}

/** Rank configurations by fractional mean score over complete benchmark rounds. */
export function CustomBenchmarkLeaderboard({ benchmarkId, devUserId, working = false, canEdit = true }: {
  benchmarkId: string;
  devUserId: string;
  working?: boolean;
  canEdit?: boolean;
}) {
  const { sort, setSort } = useLeaderboardSort();
  const { settings, query, groupsQuery, selectedGroup, groupId, partitionId, effectiveGroupId, chooseComparison, revision, setRevision, offset, setOffset, navigationRestored } = useLeaderboardComparison({ benchmarkId, devUserId, working, canEdit, sort });
  if (!navigationRestored || query.isPending) return <section aria-label="Overall leaderboard" className="space-y-4 p-4">{settings}<p className="text-muted">Loading leaderboard…</p></section>;
  if (query.isError && (!query.data || accessFailure(query.error))) {
    return (
      <section aria-label="Overall leaderboard" className="space-y-4 p-4">
        {settings}
        <p role="alert">Could not load leaderboard: {query.error.message}</p>
        {/* A removed group's recovery is in the group bar above. */}
        {!(groupId !== null && groupsQuery.data && !selectedGroup) && partitionId !== null && <button onClick={/** Recover a removed partition within the selected group. */ () => chooseComparison(effectiveGroupId)}>Show available partitions</button>}
        <button onClick={/** Retry the selected leaderboard read. */ () => void query.refetch()}>Try again</button>
        {revision !== null || offset > 0 ? (
          <button className="ml-4" onClick={/** Return to the current revision and first page. */ () => { setRevision(null); setOffset(0); }}>Show current revision</button>
        ) : null}
      </section>
    );
  }
  const data = query.data!;
  const displayedRanks = new Map<string, Set<number | null>>();
  for (const row of data.items) {
    const label = row.mean_score?.toFixed(4) ?? "";
    const ranks = displayedRanks.get(label) ?? new Set<number | null>();
    ranks.add(row.rank);
    displayedRanks.set(label, ranks);
  }
  const ks = [...new Set(data.items.flatMap(/** Collect the pass-at-k columns present in these rows. */ (row) => Object.keys(row.pass_at_k)))]
    .sort(/** Order pass-at-k columns by increasing k. */ (a, b) => Number(a) - Number(b));
  const columns = leaderboardColumns(ks);

  return (
    <section aria-label="Overall leaderboard" aria-busy={query.isPlaceholderData} className={`space-y-4 p-4${query.isPlaceholderData ? " opacity-60" : ""}`}>
      {settings}
      <BenchmarkFreshness query={query} />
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
        {" "}Pass@k estimates the chance of a solved run in k attempts (reward 1.0, or the dataset&apos;s own pass measure); fractional grades remain unchanged in the mean.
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
        <p>No configuration has completed every task for this revision yet.</p>
      ) : (
        <div className="space-y-2 overflow-x-auto">
          <SortBar sort={sort} columns={columns} setSort={setSort} />
          <table aria-label="Ranked configurations" className="w-full text-left font-mono text-xs">
            <thead><tr>{columns.map(/** Render a sortable leaderboard column heading. */ (column) => <SortHeader key={column.label} column={column} sort={sort} onSort={/** Cycle this column in the URL's order. */ (id) => setSort(nextLeaderboardSort(sort, id))} />)}</tr></thead>
            <tbody>
              {data.items.map(/** Render one ranked configuration and its evidence. */ (row) => (
                <tr key={row.configuration_id} className="border-t border-border-soft align-top">
                  <td className="p-2">{row.rank}</td>
                  <td className="p-2">{modelLabel(row.configuration)}</td>
                  <td className="p-2">{row.configuration.harness} / {row.configuration.harnessVersion}</td>
                  <td className="p-2">{row.configuration.reasoningEffort}</td>
                  <td className="p-2" title={row.mean_score?.toFixed(12)}>
                    {row.mean_score?.toFixed((displayedRanks.get(row.mean_score.toFixed(4))?.size ?? 0) > 1 ? 12 : 4)}
                  </td>
                  <td className="p-2">
                    {row.completed_rounds}
                    {row.next_round_covered_tasks > 0 ? (
                      <p className="text-faint">Next: {row.next_round_covered_tasks}/{row.task_count}</p>
                    ) : null}
                  </td>
                  <td className="p-2">{row.covered_tasks}/{row.task_count}</td>
                  <td className="p-2" title={leaderboardUsageTitle(row.usage)}>
                    {row.usage ? leaderboardTokenLabel(row.usage.per_round?.total_tokens, row.usage.total_tokens_covered_attempts, row.usage.scored_attempts) : "Not recorded"}
                  </td>
                  <td className="p-2" title={leaderboardUsageTitle(row.usage)}>{row.usage ? leaderboardDurationLabel(row.usage.per_round?.completion_seconds, row.usage.completion_duration_covered_attempts, row.usage.scored_attempts) : "Not recorded"}</td>
                  <td className="p-2" title={leaderboardUsageTitle(row.usage)}>{leaderboardCostLabel(row.usage)}</td>
                  {ks.map(/** Render the configuration pass-at-k estimate. */ (k) => (
                    <td className="p-2" key={k}>
                      {row.pass_at_k[k] === undefined ? "—" : `${(100 * row.pass_at_k[k]).toFixed(2)}%`}
                    </td>
                  ))}
                  <td className="p-2"><Evidence row={row} benchmarkId={benchmarkId} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {data.total > data.limit || offset > 0 ? (
        <nav aria-label="Leaderboard pages">
          <button disabled={offset === 0} onClick={/** Load the preceding leaderboard page. */ () => setOffset(Math.max(0, offset - data.limit))}>Previous</button>
          {" "}<span>{data.items.length ? `${offset + 1}–${Math.min(offset + data.limit, data.total)} of ${data.total}` : `No results on this page · ${data.total} total`}</span>{" "}
          <button disabled={offset + data.limit >= data.total} onClick={/** Load the next leaderboard page. */ () => setOffset(offset + data.limit)}>Next</button>
        </nav>
      ) : null}
      {data.incomplete.length > 0 ? (
        <div>
          <h3>{data.incomplete.some((row) => (row.machine_measure_coverage?.execution_integrity ?? 0) > 0) ? "Unranked machine results" : "In progress · unranked"}</h3>
          {data.incomplete.map(/** Render an incomplete configuration and its coverage. */ (row) => (
            <div key={row.configuration_id} className="my-3 font-mono text-xs">
              <p>
                {modelLabel(row.configuration)} · {row.configuration.harness} / {row.configuration.harnessVersion}
                {" · "}{row.configuration.reasoningEffort} · {row.covered_tasks}/{row.task_count} tasks
              </p>
              {(row.machine_measure_coverage?.execution_integrity ?? 0) > 0 && <p>Execution integrity: {row.machine_measure_coverage?.execution_integrity}; machine task scores: {row.machine_measure_coverage?.task_score ?? 0}. Human choices and coverage are shown in the run group.</p>}
              <Evidence row={row} benchmarkId={benchmarkId} />
            </div>
          ))}
        </div>
      ) : null}
    </section>
  );
}
