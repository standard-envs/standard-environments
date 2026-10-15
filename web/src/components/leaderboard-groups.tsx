"use client";

import { useState } from "react";
import { previewLeaderboardGroup, saveLeaderboardGroups, type ComparisonGroup, type LeaderboardGroups } from "@/data/custom-benchmark-leaderboard";

/** Start a fixed comparison from currently visible task and harness choices. */
export function newComparisonGroup(settings: LeaderboardGroups, name: string): ComparisonGroup {
  return { group_id: crypto.randomUUID(), name, legacy: false, unavailable: false, task_ids: settings.tasks.map((t) => t.task_id), run_group_ids: null,
    task_version_from: settings.task_versions[0] ?? 1, task_version_to: settings.task_versions.at(-1) ?? 1,
    harness_versions: settings.harness_versions, task_versions: "combine", harnesses: "separate", harness_version_mode: "separate" };
}

/** Edit a saved comparison snapshot and preview its independent partitions. */
export function LeaderboardGroupEditor({ benchmarkId, settings: initialSettings, initial, onSaved, onClose, onReload }: {
  benchmarkId: string; settings: LeaderboardGroups; initial: ComparisonGroup;
  onSaved: (id: string) => Promise<void>; onClose: () => void; onReload?: () => void;
}) {
  const [settings] = useState(initialSettings);
  const [group, setGroup] = useState(initial);
  const [preview, setPreview] = useState<Awaited<ReturnType<typeof previewLeaderboardGroup>>>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [filter, setFilter] = useState("");
  const versions = [...new Set([...settings.task_versions, group.task_version_from, group.task_version_to])].sort((a, b) => a - b);
  const valid = !group.unavailable && group.name.trim() && (group.legacy || (group.task_ids.length > 0 && group.task_version_from <= group.task_version_to && Object.keys(group.harness_versions).length > 0 && Object.values(group.harness_versions).every((v) => v.length > 0) && (group.run_group_ids === null || group.run_group_ids.length > 0)));

  /** Discard a preview when its pending settings change. */
  function edit(patch: Partial<ComparisonGroup>) { setGroup({ ...group, ...patch }); setPreview(undefined); }

  /** Submit the edited snapshot or calculate its preview without saving. */
  async function submit(save: boolean) {
    setBusy(true); setError(undefined);
    try {
      if (save) {
        const groups = settings.groups.some((g) => g.group_id === group.group_id) ? settings.groups.map((g) => g.group_id === group.group_id ? group : g) : [...settings.groups, group];
        await saveLeaderboardGroups(benchmarkId, settings.version, groups);
        await onSaved(group.group_id);
      } else setPreview(await previewLeaderboardGroup(benchmarkId, group));
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(false); }
  }

  return <div aria-label="Comparison group settings" className="space-y-4 border border-border-soft p-4">
    {group.unavailable && <p role="alert">Some saved task families or runs are unavailable. Choose explicit visible settings to replace them.</p>}
    {group.unavailable && <button disabled={settings.archived} onClick={() => edit({ ...newComparisonGroup(settings, group.name), group_id: group.group_id })}>Choose visible comparison settings</button>}
    <h3>{settings.groups.some((g) => g.group_id === group.group_id) ? "Edit group" : "Create group"}</h3>
    <fieldset disabled={busy || settings.archived} className="space-y-4">
      <legend className="sr-only">Comparison group settings</legend>
      <label className="block">Group name <input aria-label="Group name" value={group.name} maxLength={100} onChange={(e) => edit({ name: e.target.value })} className="border border-border-soft p-1" /></label>
      {group.legacy ? <><p>This group preserves the existing task source, task selection and version matching. Rename it here, or choose explicit comparison settings to select allowed values.</p><button onClick={() => edit({ ...newComparisonGroup(settings, group.name), group_id: group.group_id })}>Customize comparison</button></> : <>
        <details><summary className="cursor-pointer border border-border-soft p-2">Tasks ({group.task_ids.length} selected)</summary><p className="text-sm text-muted">Select task families across versions. The version range below applies to every selected task.</p>
          <label className="block">Find tasks <input aria-label="Find group tasks" value={filter} onChange={(e) => setFilter(e.target.value)} /></label>
          <div className="flex gap-4"><button onClick={() => edit({ task_ids: settings.tasks.map((t) => t.task_id) })}>Select all tasks</button><button onClick={() => edit({ task_ids: [] })}>Clear tasks</button></div>
          <div role="region" aria-label="Group task families" className="max-h-60 overflow-auto space-y-1">
            {settings.tasks.filter((t) => `${t.org}/${t.task_name}`.toLowerCase().includes(filter.toLowerCase())).map((task) => <label key={task.task_id} className="block"><input type="checkbox" checked={group.task_ids.includes(task.task_id)} onChange={(e) => edit({ task_ids: e.target.checked ? [...group.task_ids, task.task_id] : group.task_ids.filter((id) => id !== task.task_id) })} /> {task.task_name} <span className="text-muted">{task.org} · v{task.versions.join(", v")}</span></label>)}
          </div><p>{group.task_ids.length} task families selected.</p>
        </details>
        <div className="flex flex-wrap gap-4">
          <label>Task versions From <select aria-label="Task versions From" value={group.task_version_from} onChange={(e) => edit({ task_version_from: Number(e.target.value) })}>{versions.map((v) => <option key={v} value={v}>v{v}</option>)}</select></label>
          <label>To <select aria-label="Task versions To" value={group.task_version_to} onChange={(e) => edit({ task_version_to: Number(e.target.value) })}>{versions.map((v) => <option key={v} value={v}>v{v}</option>)}</select></label>
          <label>Task version comparisons <select aria-label="Task version comparisons" value={group.task_versions} onChange={(e) => edit({ task_versions: e.target.value as "combine" | "separate" })}><option value="combine">Combine allowed versions</option><option value="separate">Separate version sets</option></select></label>
        </div>
        <p className="text-sm text-muted">The inclusive range stays fixed until edited. New versions outside it are excluded. Separate keeps each run’s executed task version set in its own leaderboard.</p>
        <div><h4>Contributing runs</h4>
          <label className="block"><input type="radio" name="group-runs" checked={group.run_group_ids === null} onChange={() => edit({ run_group_ids: null })} /> All benchmark runs, including new eligible runs</label>
          <label className="block"><input type="radio" name="group-runs" checked={group.run_group_ids !== null} onChange={() => edit({ run_group_ids: settings.run_groups.map((r) => r.group_id) })} /> Selected run groups</label>
          {group.run_group_ids !== null && <div className="max-h-48 overflow-auto">{settings.run_groups.map((run) => <label className="block" key={run.group_id}><input type="checkbox" checked={group.run_group_ids?.includes(run.group_id)} onChange={(e) => edit({ run_group_ids: e.target.checked ? [...group.run_group_ids!, run.group_id] : group.run_group_ids!.filter((id) => id !== run.group_id) })} /> Run {run.group_id.slice(0, 8)} · {new Date(run.created_at).toLocaleString()} · {run.eligible_trials} eligible attempts</label>)}</div>}
        </div>
        <details><summary className="cursor-pointer border border-border-soft p-2">Harnesses and versions ({Object.keys(group.harness_versions).length} selected)</summary>{Object.entries({ ...settings.harness_versions, ...Object.fromEntries(Object.entries(group.harness_versions).map(([h, v]) => [h, [...new Set([...(settings.harness_versions[h] ?? []), ...v])]])) }).map(([harness, allowed]) => <fieldset key={harness} className="my-2"><legend><label><input type="checkbox" checked={harness in group.harness_versions} onChange={(e) => {
          const next = { ...group.harness_versions }; if (e.target.checked) next[harness] = allowed; else delete next[harness]; edit({ harness_versions: next });
        }} /> {harness}</label></legend><div className="ml-6 flex flex-wrap gap-4">{allowed.map((version) => <label key={version}><input type="checkbox" disabled={!(harness in group.harness_versions)} checked={group.harness_versions[harness]?.includes(version) ?? false} onChange={(e) => edit({ harness_versions: { ...group.harness_versions, [harness]: e.target.checked ? [...group.harness_versions[harness], version] : group.harness_versions[harness].filter((v) => v !== version) } })} /> {version}</label>)}</div></fieldset>)}</details>
        <div className="flex flex-wrap gap-4">
          <label>Harness comparisons <select aria-label="Harness comparisons" value={group.harnesses} onChange={(e) => edit({ harnesses: e.target.value as "combine" | "separate" })}><option value="separate">Separate harnesses</option><option value="combine">Combine allowed harnesses</option></select></label>
          <label>Harness version comparisons <select aria-label="Harness version comparisons" value={group.harness_version_mode} onChange={(e) => edit({ harness_version_mode: e.target.value as "combine" | "separate" })}><option value="separate">Separate harness versions</option><option value="combine">Combine allowed harness versions</option></select></label>
        </div>
        <p className="text-sm text-muted">Separate creates independent leaderboard partitions. Combine pools only checked values. Model, reasoning and other frozen settings always remain distinct rows.</p>
      </>}
    </fieldset>
    {settings.archived && <p>This benchmark is archived; groups are read-only.</p>}
    {error && <p role="alert">{error} {onReload && <button disabled={busy} onClick={onReload}>Reload settings (discard edits)</button>}</p>}
    {preview && <div aria-label="Group preview" className="space-y-2"><h4>Preview · {preview.partitions.length} independent leaderboards</h4>{preview.partitions.map((part) => <p key={part.partition_id}>{part.label} · {part.run_group_ids.length} contributing runs · {part.covered_tasks}/{part.task_count} tasks · {part.eligible_trials} eligible attempts</p>)}<p>{preview.total} ranked configurations in the first partition.</p>{Object.entries(preview.exclusions).map(([reason, count]) => <p key={reason}>{reason}: {count}</p>)}</div>}
    <div className="flex gap-4"><button disabled={busy || !valid || group.legacy} onClick={() => void submit(false)}>Preview comparisons</button><button disabled={busy || settings.archived || !valid} onClick={() => void submit(true)}>{busy ? "Working…" : "Save group and recalculate"}</button><button disabled={busy} onClick={onClose}>Cancel</button></div>
  </div>;
}
