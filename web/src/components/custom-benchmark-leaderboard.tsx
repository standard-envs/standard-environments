"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { LeaderboardGroupEditor, newComparisonGroup } from "@/components/leaderboard-groups";
import { LeaderboardSettingsPanel } from "@/components/leaderboard-settings";
import { frozenSuffix, judgesText, optionsText } from "@/lib/leaderboard-format";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { fetchBenchmarkLeaderboard, fetchLeaderboardGroups, type ComparisonGroup, type BenchmarkLeaderboardRow } from "@/data/custom-benchmark-leaderboard";

/** Show the model's frozen sampling, quantization and load settings. */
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
      {row.original_configurations.length > 0 && <details><summary>Original configurations ({row.original_configurations.length})</summary><pre className="whitespace-pre-wrap">{JSON.stringify(row.original_configurations, null, 2)}</pre></details>}
      <p className="my-2 break-all">Configuration: {row.configuration_id}</p>
      <table className="w-full text-left">
        <caption className="text-left">Task grades by round</caption>
        <thead><tr><th>Task</th><th>Round</th><th>Grade</th><th>Evidence</th></tr></thead>
        <tbody>
          {row.evidence.map((item) => (
            <tr key={item.trial_id}>
              <td><Link href={`/tasks/${item.task_id}/inspect`}>{item.task_name}</Link>{item.task_version != null && <span> · v{item.task_version}</span>}{item.task_digest && <span className="block text-faint">{item.task_digest.slice(7, 19)}</span>}</td>
              <td>{item.round_number}{!item.included ? " (in progress)" : ""}</td>
              <td>{item.score.toFixed(4)}</td>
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
export function CustomBenchmarkLeaderboard({ benchmarkId, devUserId, working = false }: {
  benchmarkId: string;
  devUserId: string;
  working?: boolean;
}) {
  const queryClient = useQueryClient();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [revision, setRevision] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const [groupId, setGroupId] = useState<string | null>(null);
  const [partitionId, setPartitionId] = useState<string | null>(null);
  const [editing, setEditing] = useState<ComparisonGroup>();
  const [editorRevision, setEditorRevision] = useState(0);
  const editorSession = useRef(0);
  const groupsQuery = useQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(devUserId, benchmarkId), "groups"],
    queryFn: ({ signal }) => fetchLeaderboardGroups(benchmarkId, signal),
    refetchOnWindowFocus: false,
  });
  useEffect(() => {
    /** Restore comparison navigation from a shared link or browser history. */
    function restore() {
      const params = new URLSearchParams(window.location.search);
      setGroupId(params.get("leaderboard_group")); setPartitionId(params.get("leaderboard_partition"));
      setRevision(null); setOffset(0);
    }
    restore(); window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, []);
  /** Keep comparison identities in the URL and reset pagination together. */
  function chooseComparison(id: string | null, partition: string | null = null) {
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
    setEditorRevision((value) => value + 1);
  }
  /** Apply refreshed settings only while the requesting editor is still open. */
  async function reloadEditor() {
    if (!editing) return;
    const session = editorSession.current;
    const result = await groupsQuery.refetch();
    if (result.data && editorSession.current === session) {
      openEditor(result.data.groups.find((g) => g.group_id === editing.group_id) ?? newComparisonGroup(result.data, editing.name));
    }
  }

  const effectiveGroupId = groupId ?? groupsQuery.data?.groups[0]?.group_id ?? null;
  const query = useQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(devUserId, benchmarkId), effectiveGroupId, partitionId, revision, offset],
    queryFn: ({ signal }) => fetchBenchmarkLeaderboard(benchmarkId, revision, offset, signal, effectiveGroupId, partitionId),
    refetchInterval: working ? 10_000 : 30_000,
    placeholderData: (previous, previousQuery) => JSON.stringify(previousQuery?.queryKey.slice(-4, -2)) === JSON.stringify([effectiveGroupId, partitionId]) ? previous : undefined,
  });
  const groupSettings = groupsQuery.data;
  const selectedGroup = groupSettings?.groups.find((g) => g.group_id === groupId) ?? (groupId ? undefined : groupSettings?.groups[0]);
  const settings = <div className="space-y-3">
    {groupsQuery.isPending && <p role="status">Loading comparison groups…</p>}
    {groupsQuery.isError && <p role="status">Could not load comparison groups: {groupsQuery.error.message} <button onClick={() => void groupsQuery.refetch()}>Retry groups</button></p>}
    {groupSettings && <>
      <div className="flex flex-wrap items-center gap-4"><label>Leaderboard group <select aria-label="Leaderboard group" value={groupId ?? groupSettings.groups[0]?.group_id} onChange={(e) => chooseComparison(e.target.value)}>{groupSettings.groups.map((group) => <option key={group.group_id} value={group.group_id}>{group.name}</option>)}</select></label>
      <button disabled={groupSettings.archived} onClick={() => openEditor(newComparisonGroup(groupSettings, `Group ${groupSettings.groups.length + 1}`))}>Create group</button>
      <button disabled={!selectedGroup} onClick={() => openEditor(selectedGroup)}>Edit group</button>
      <button disabled={groupSettings.archived || !selectedGroup} onClick={() => selectedGroup && openEditor(selectedGroup.legacy ? newComparisonGroup(groupSettings, `${selectedGroup.name} copy`) : { ...selectedGroup, group_id: crypto.randomUUID(), name: `${selectedGroup.name} copy` })}>Duplicate group</button></div>
      {editing && <LeaderboardGroupEditor key={`${editing.group_id}:${editorRevision}`} benchmarkId={benchmarkId} settings={groupSettings} initial={editing} onReload={() => void reloadEditor()} onClose={() => openEditor()} onSaved={async (id) => {
        openEditor(); chooseComparison(id);
        await queryClient.cancelQueries({ queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) });
        // Groups extend this prefix, so this refreshes their list and save token too.
        await queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) });
      }} />}
    </>}
    {(!selectedGroup || selectedGroup.legacy) && <>

    <button onClick={/** Toggle the task settings editor. */ () => setSettingsOpen(!settingsOpen)} aria-expanded={settingsOpen}>Leaderboard settings</button>
    {settingsOpen && <LeaderboardSettingsPanel benchmarkId={benchmarkId} devUserId={devUserId} onClose={/** Dismiss the editor without saving. */ () => setSettingsOpen(false)} onSaved={/** Discard stale reads and refresh the current leaderboard after saving. */ async () => {
      await queryClient.cancelQueries({ queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) });
      setRevision(null); setOffset(0); setSettingsOpen(false);
      await queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) });
    }} />}
    </>}
  </div>;
  if (query.isPending) return <section aria-label="Overall leaderboard" className="space-y-4 p-4">{settings}<p className="text-muted">Loading leaderboard…</p></section>;
  if (query.isError) {
    return (
      <section aria-label="Overall leaderboard" className="space-y-4 p-4">
        {settings}
        <p role="alert">Could not load leaderboard: {query.error.message}</p>
        {groupId !== null && groupSettings && !selectedGroup
          ? <button onClick={() => chooseComparison(null)}>Show available groups</button>
          : partitionId !== null && <button onClick={() => chooseComparison(effectiveGroupId)}>Show available partitions</button>}
        <button onClick={/** Retry the selected leaderboard read. */ () => void query.refetch()}>Try again</button>
        {revision !== null || offset > 0 ? (
          <button className="ml-4" onClick={() => { setRevision(null); setOffset(0); }}>Show current revision</button>
        ) : null}
      </section>
    );
  }
  const data = query.data;
  const displayedRanks = new Map<string, Set<number | null>>();
  for (const row of data.items) {
    const label = row.mean_score?.toFixed(4) ?? "";
    const ranks = displayedRanks.get(label) ?? new Set<number | null>();
    ranks.add(row.rank);
    displayedRanks.set(label, ranks);
  }
  const ks = [...new Set(data.items.flatMap((row) => Object.keys(row.pass_at_k)))]
    .sort((a, b) => Number(a) - Number(b));
  const headings = ["Rank", "Model", "Harness / version", "Reasoning", "Mean score", "Rounds", "Tasks", ...ks.map((k) => `pass@${k}`), "Details"];

  return (
    <section aria-label="Overall leaderboard" aria-busy={query.isPlaceholderData} className={`space-y-4 p-4${query.isPlaceholderData ? " opacity-60" : ""}`}>
      {settings}
      {data.partitions.length > 0 && <label>Comparison partition <select aria-label="Comparison partition" value={partitionId ?? data.partition_id ?? ""} onChange={(e) => chooseComparison(effectiveGroupId, e.target.value)}>{data.partitions.map((part) => <option key={part.partition_id} value={part.partition_id}>{part.label} · {part.covered_tasks}/{part.task_count} tasks · {part.run_group_ids.length} runs</option>)}</select></label>}
      {Object.entries(data.exclusions).some(([, count]) => count > 0) && <details><summary>Evidence exclusions</summary>{Object.entries(data.exclusions).map(([reason, count]) => <p key={reason}>{reason}: {count}</p>)}</details>}
      {data.revisions.length > 0 && <label>
        Benchmark revision{" "}
        <select
          aria-label="Benchmark revision"
          value={revision ?? data.revision}
          onChange={(event) => { setRevision(data.revisions.find((item) => item.digest === event.target.value)?.current ? null : event.target.value); setOffset(0); }}
        >
          {data.revisions.map((item) => (
            <option key={item.digest} value={item.digest}>
              {item.current ? "Current" : "Historical"} · {item.digest.slice(7, 19)} · {item.task_count} tasks
            </option>
          ))}
        </select>
      </label>}
      <p className="text-sm">Task versions: {selectedGroup && !selectedGroup.legacy ? `v${selectedGroup.task_version_from}–v${selectedGroup.task_version_to} · ${selectedGroup.task_versions === "combine" ? "Combined" : "Separate version sets"}` : data.ignore_task_versions ? "Any version" : "Exact versions"}</p>
      <p className="text-sm text-muted">
        Ranked by mean score across complete rounds. Each round includes every selected task under the group’s comparison rules. Model, reasoning and other frozen settings remain distinct.
        {" "}Pass@k estimates the chance of a full-mark score (≥ 1) in k attempts; fractional grades remain unchanged in the mean.
      </p>
      {data.unresolved_group_ids.length > 0 ? (
        <details className="text-sm text-muted">
          <summary>{data.unresolved_group_ids.length} historical runs have no verifiable full benchmark revision and are excluded.</summary>
          {data.unresolved_group_ids.map((id) => (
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
            <thead><tr>{headings.map((heading) => <th className="p-2" key={heading}>{heading}</th>)}</tr></thead>
            <tbody>
              {data.items.map((row) => (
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
                  {ks.map((k) => (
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
          <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - data.limit))}>Previous</button>
          {" "}<span>{data.items.length ? `${offset + 1}–${Math.min(offset + data.limit, data.total)} of ${data.total}` : `No results on this page · ${data.total} total`}</span>{" "}
          <button disabled={offset + data.limit >= data.total} onClick={() => setOffset(offset + data.limit)}>Next</button>
        </nav>
      ) : null}
      {data.incomplete.length > 0 ? (
        <div>
          <h3>In progress · unranked</h3>
          {data.incomplete.map((row) => (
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
