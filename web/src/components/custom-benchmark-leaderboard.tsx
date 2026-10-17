"use client";

import { useBenchmarkQuery, accessFailure } from "@/lib/benchmark-cache/provider";
import { BenchmarkFreshness } from "@/components/benchmark-freshness";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { LeaderboardGroupEditor, newComparisonGroup } from "@/components/leaderboard-groups";
import { LeaderboardSettingsPanel } from "@/components/leaderboard-settings";
import { leaderboardCostLabel, leaderboardDurationLabel, leaderboardTokenLabel, leaderboardUsageTitle } from "@/lib/leaderboard-usage";
import { frozenSuffix, judgesText, optionsText } from "@/lib/leaderboard-format";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { fetchBenchmarkLeaderboard, fetchLeaderboardGroups, fetchLeaderboardGroupsSummary, type LeaderboardGroups, type ComparisonGroup, type BenchmarkLeaderboardRow } from "@/data/custom-benchmark-leaderboard";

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
      {row.usage && <div className="my-2 whitespace-normal" title={leaderboardUsageTitle(row.usage)}>
        <p>Input tokens: {leaderboardTokenLabel(row.usage.input_tokens, row.usage.input_covered_attempts, row.usage.scored_attempts)} · Output tokens: {leaderboardTokenLabel(row.usage.output_tokens, row.usage.output_covered_attempts, row.usage.scored_attempts)} · Cached input: {leaderboardTokenLabel(row.usage.cached_input_tokens, row.usage.cached_input_covered_attempts, row.usage.scored_attempts)} (included in input)</p>
        <p>Average trial completion: {leaderboardDurationLabel(row.usage.average_completion_seconds, row.usage.completion_duration_covered_attempts, row.usage.scored_attempts)} · {row.usage.completion_duration_covered_attempts}/{row.usage.scored_attempts} attempts. Includes setup and grading; excludes queue time and earlier retries.</p>
        <p>Usage across {row.usage.scored_attempts} scored attempts, including underlying agent retries. Total tokens = input + output.</p>
        <p>{row.usage.retained_metrics?.pricing_basis}</p>
      </div>}
      <p className="my-2 break-all">Configuration: {row.configuration_id}</p>
      <table className="w-full text-left">
        <caption className="text-left">Task grades by round</caption>
        <thead><tr><th>Task</th><th>Round</th><th>Grade</th><th>Completion</th><th>Evidence</th></tr></thead>
        <tbody>
          {row.evidence.map(/** Render the original task grade and its evidence links. */ (item) => (
            <tr key={item.trial_id}>
              <td><Link href={`/tasks/${item.task_id}/inspect`}>{item.task_name}</Link>{item.task_version != null && <span> · v{item.task_version}</span>}{item.task_digest && <span className="block text-faint">{item.task_digest.slice(7, 19)}</span>}</td>
              <td>{item.round_number}{!item.included ? " (in progress)" : ""}</td>
              <td>{item.score.toFixed(4)}</td>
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
  const queryClient = useQueryClient();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [revision, setRevision] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const [groupId, setGroupId] = useState<string | null>(null);
  const [partitionId, setPartitionId] = useState<string | null>(null);
  const [navigationRestored, setNavigationRestored] = useState(false);
  const [editing, setEditing] = useState<ComparisonGroup>();
  const [editorRevision, setEditorRevision] = useState(0);
  const editorSession = useRef(0);
  const [editorSettings, setEditorSettings] = useState<LeaderboardGroups>();
  const [editorLoading, setEditorLoading] = useState(false);
  const [editorError, setEditorError] = useState<string>();
  const groupsQuery = useBenchmarkQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(devUserId, benchmarkId), "groups-summary"],
    queryFn: /** Load visible comparison metadata. */ ({ signal }) => fetchLeaderboardGroupsSummary(benchmarkId, signal),
    refetchOnWindowFocus: false,
  });
  useEffect(/** Ignore editor requests after leaving this view. */ () => {
    return /** Invalidate pending editor responses on unmount. */ () => { editorSession.current += 1; };
  }, []);
  useEffect(/** Follow shared comparison links and browser history. */ () => {
    /** Restore comparison navigation from a shared link or browser history. */
    function restore() {
      const params = new URLSearchParams(window.location.search);
      openEditor();
      setGroupId(params.get("leaderboard_group")); setPartitionId(params.get("leaderboard_partition"));
      setRevision(null); setOffset(0); setNavigationRestored(true);
    }
    restore(); window.addEventListener("popstate", restore);
    return /** Detach comparison navigation when the view closes. */ () => window.removeEventListener("popstate", restore);
  }, []);
  /** Keep comparison identities in the URL and reset pagination together. */
  function chooseComparison(id: string | null, partition: string | null = null) {
    openEditor();
    setGroupId(id); setPartitionId(partition); setRevision(null); setOffset(0);
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("leaderboard_group", id); else url.searchParams.delete("leaderboard_group");
    if (partition) url.searchParams.set("leaderboard_partition", partition); else url.searchParams.delete("leaderboard_partition");
    window.history.pushState(null, "", url);
  }

  /** Replace or close the editor and invalidate reloads from the preceding session. */
  function openEditor(group?: ComparisonGroup) {
    editorSession.current += 1;
    setEditing(group);
    setEditorError(undefined);
    setEditorLoading(false);
    setEditorRevision(/** Advance the editor key for a new settings snapshot. */ (value) => value + 1);
  }
  /** Load current editor choices only when an editing action needs them. */
  async function prepareEditor(mode: "create" | "edit" | "duplicate" | "reload", group?: ComparisonGroup) {
    const session = ++editorSession.current;
    setEditorLoading(true); setEditorError(undefined);
    try {
      const settings = await queryClient.fetchQuery({
        queryKey: [...customBenchmarkKeys.leaderboard(devUserId, benchmarkId), "groups"],
        queryFn: /** Read choices with a current optimistic save token. */ ({ signal }) => fetchLeaderboardGroups(benchmarkId, signal),
        staleTime: 0,
      });
      if (editorSession.current !== session) return;
      const current = settings.groups.find(/** Resolve the selected group in the fresh snapshot. */ (g) => g.group_id === group?.group_id);
      let nextGroup: ComparisonGroup;
      switch (mode) {
        case "create":
          nextGroup = newComparisonGroup(settings, `Group ${settings.groups.length + 1}`);
          break;
        case "reload":
          nextGroup = current ?? newComparisonGroup(settings, group?.name ?? "New group");
          break;
        case "edit":
        case "duplicate":
          if (!current) {
            void groupsQuery.refetch();
            throw new Error("This group was removed. Choose another group from the refreshed list.");
          }
          nextGroup = current;
          if (mode === "duplicate") {
            nextGroup = current.legacy ? newComparisonGroup(settings, `${current.name} copy`)
              : { ...current, group_id: crypto.randomUUID(), name: `${current.name} copy` };
          }
          break;
      }
      setEditorSettings(settings);
      openEditor(nextGroup);
    } catch (error) {
      if (editorSession.current === session) setEditorError(error instanceof Error ? error.message : "Could not load editor choices.");
    } finally {
      if (editorSession.current === session) setEditorLoading(false);
    }
  }

  const effectiveGroupId = groupId ?? groupsQuery.data?.groups[0]?.group_id ?? null;
  const query = useBenchmarkQuery({
    enabled: navigationRestored && !groupsQuery.isPending,
    queryKey: [...customBenchmarkKeys.leaderboard(devUserId, benchmarkId), effectiveGroupId, partitionId, revision, offset],
    queryFn: /** Read scores for the named comparison and page. */ ({ signal }) => fetchBenchmarkLeaderboard(benchmarkId, { revision, offset, signal, groupId: effectiveGroupId, partitionId }),
    refetchInterval: working ? 10_000 : 30_000,
    placeholderData: /** Retain prior scores only within the same comparison. */ (previous, previousQuery) => JSON.stringify(previousQuery?.queryKey.slice(-4, -2)) === JSON.stringify([effectiveGroupId, partitionId]) ? previous : undefined,
  });
  const groupSettings = groupsQuery.data;
  const selectedGroup = groupSettings?.groups.find(/** Find the selected saved group. */ (g) => g.group_id === groupId) ?? (groupId ? undefined : groupSettings?.groups[0]);
  const settings = <div className="space-y-3">
    {groupsQuery.isPending && <p role="status">Loading comparison groups…</p>}
    {groupsQuery.isError && <p role="status">Could not load comparison groups: {groupsQuery.error.message} <button onClick={/** Retry loading the saved comparison settings. */ () => void groupsQuery.refetch()}>Retry groups</button></p>}
    {groupSettings && <>
      <div className="flex flex-wrap items-center gap-4"><label>Leaderboard group <select aria-label="Leaderboard group" value={groupId ?? groupSettings.groups[0]?.group_id} onChange={/** Select a group and reset its partition and page. */ (e) => chooseComparison(e.target.value)}>{groupSettings.groups.map(/** Render each saved group as a selector option. */ (group) => <option key={group.group_id} value={group.group_id}>{group.name}</option>)}</select></label>
      <button disabled={!canEdit || groupSettings.archived || editorLoading} onClick={/** Load choices for a new group. */ () => void prepareEditor("create")}>Create group</button>
      <button disabled={!canEdit || !selectedGroup || editorLoading} onClick={/** Load choices for the selected group. */ () => void prepareEditor("edit", selectedGroup)}>Edit group</button>
      <button disabled={!canEdit || groupSettings.archived || !selectedGroup || editorLoading} onClick={/** Load choices for a copy of the selected group. */ () => void prepareEditor("duplicate", selectedGroup)}>Duplicate group</button></div>
      {editorLoading && <p role="status">Loading editor choices…</p>}
      {editorError && <p role="alert">{editorError}</p>}
      {editing && editorSettings && <LeaderboardGroupEditor key={`${editing.group_id}:${editorRevision}`} benchmarkId={benchmarkId} settings={editorSettings} initial={editing} onReload={/** Reload settings for the current editor session. */ () => void prepareEditor("reload", editing)} onClose={/** Close the editor and invalidate pending reloads. */ () => openEditor()} onSaved={/** Select the saved group and refresh its settings and scores. */ async (id) => {
        openEditor(); chooseComparison(id);
        await queryClient.cancelQueries({ queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) });
        // Groups extend this prefix, so this refreshes their list and save token too.
        await queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) });
      }} />}
    </>}
    {(!selectedGroup || selectedGroup.legacy) && <>

    <button disabled={!canEdit} onClick={/** Toggle the task settings editor. */ () => setSettingsOpen(!settingsOpen)} aria-expanded={settingsOpen}>Leaderboard settings</button>
    {settingsOpen && <LeaderboardSettingsPanel benchmarkId={benchmarkId} devUserId={devUserId} onClose={/** Dismiss the editor without saving. */ () => setSettingsOpen(false)} onSaved={/** Discard stale reads and refresh the current leaderboard after saving. */ async () => {
      await queryClient.cancelQueries({ queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) });
      setRevision(null); setOffset(0); setSettingsOpen(false);
      await queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) });
    }} />}
    </>}
  </div>;
  if (!navigationRestored || query.isPending) return <section aria-label="Overall leaderboard" className="space-y-4 p-4">{settings}<p className="text-muted">Loading leaderboard…</p></section>;
  if (query.isError && (!query.data || accessFailure(query.error))) {
    return (
      <section aria-label="Overall leaderboard" className="space-y-4 p-4">
        {settings}
        <p role="alert">Could not load leaderboard: {query.error.message}</p>
        {groupId !== null && groupSettings && !selectedGroup
          ? <button onClick={/** Recover a removed group by clearing both selectors. */ () => chooseComparison(null)}>Show available groups</button>
          : partitionId !== null && <button onClick={/** Recover a removed partition within the selected group. */ () => chooseComparison(effectiveGroupId)}>Show available partitions</button>}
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
  const headings = ["Rank", "Model", "Harness / version", "Reasoning", "Mean score", "Rounds", "Tasks", "Total tokens", "Total completion time", "Total cost", ...ks.map(/** Label each pass-at-k column. */ (k) => `pass@${k}`), "Details"];

  return (
    <section aria-label="Overall leaderboard" aria-busy={query.isPlaceholderData} className={`space-y-4 p-4${query.isPlaceholderData ? " opacity-60" : ""}`}>
      {settings}
      <BenchmarkFreshness query={query} />
      {data.partitions.length > 1 && <label>Comparison partition <select aria-label="Comparison partition" value={partitionId ?? data.partition_id ?? ""} onChange={/** Select a partition and reset its page. */ (e) => chooseComparison(effectiveGroupId, e.target.value)}>{data.partitions.map(/** Render each independent comparison partition. */ (part) => <option key={part.partition_id} value={part.partition_id}>{part.label} · {part.covered_tasks}/{part.task_count} tasks · {part.run_group_ids.length} runs</option>)}</select></label>}
      {data.partitions.length === 1 && <p className="text-sm text-muted">Tasks: {data.partitions[0].covered_tasks}/{data.partitions[0].task_count} · Contributing runs: {data.partitions[0].run_group_ids.length}</p>}
      {Object.entries(data.exclusions).some(/** Show exclusions only when some evidence was excluded. */ ([, count]) => count > 0) && <details><summary>Evidence exclusions</summary>{Object.entries(data.exclusions).map(/** Render each evidence exclusion count. */ ([reason, count]) => <p key={reason}>{reason}: {count}</p>)}</details>}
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
        {" "}Pass@k estimates the chance of a full-mark score (≥ 1) in k attempts; fractional grades remain unchanged in the mean.
      </p>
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
        <div className="overflow-x-auto">
          <table aria-label="Ranked configurations" className="w-full text-left font-mono text-xs">
            <thead><tr>{headings.map(/** Render a leaderboard column heading. */ (heading) => <th className="p-2" key={heading}>{heading}</th>)}</tr></thead>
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
                    {row.usage ? leaderboardTokenLabel(row.usage.total_tokens, row.usage.total_tokens_covered_attempts, row.usage.scored_attempts) : "Not recorded"}
                  </td>
                  <td className="p-2" title={leaderboardUsageTitle(row.usage)}>{row.usage ? leaderboardDurationLabel(row.usage.total_completion_seconds, row.usage.completion_duration_covered_attempts, row.usage.scored_attempts) : "Not recorded"}</td>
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
          <h3>In progress · unranked</h3>
          {data.incomplete.map(/** Render an incomplete configuration and its coverage. */ (row) => (
            <div key={row.configuration_id} className="my-3 font-mono text-xs">
              <p>
                {modelLabel(row.configuration)} · {row.configuration.harness} / {row.configuration.harnessVersion}
                {" · "}{row.configuration.reasoningEffort} · {row.covered_tasks}/{row.task_count} tasks
              </p>
              <Evidence row={row} benchmarkId={benchmarkId} />
            </div>
          ))}
        </div>
      ) : null}
    </section>
  );
}
