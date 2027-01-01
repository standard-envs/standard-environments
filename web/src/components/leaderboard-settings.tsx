"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { fetchLeaderboardSettings, saveLeaderboardSettings, type LeaderboardSettings } from "@/data/custom-benchmark-leaderboard";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";

/** Edit an exact selection against the membership token that opened this form. */
function SelectionForm({ benchmarkId, settings: initialSettings, canEdit, onSaved, onCancel, onReload }: {
  benchmarkId: string; settings: LeaderboardSettings; canEdit: boolean; onSaved: () => Promise<void>; onCancel: () => void; onReload: () => void;
}) {
  const [settings] = useState(initialSettings);
  const readOnly = !canEdit || settings.archived;
  const [sourceGroup, setSourceGroup] = useState(settings.source_group_id);
  const [ignoreVersions, setIgnoreVersions] = useState(settings.ignore_task_versions);
  const [groupTasks, setGroupTasks] = useState(settings.run_groups.find(/** Find the saved source. */ (group) => group.group_id === sourceGroup)?.tasks ?? []);
  const [sourceVersion, setSourceVersion] = useState(settings.run_groups.find(/** Read the saved source token. */ (group) => group.group_id === sourceGroup)?.version ?? null);
  const tasks = sourceGroup ? groupTasks : settings.tasks;
  const [all, setAll] = useState(settings.task_ids === null);
  const [selected, setSelected] = useState(/** Seed the saved selection once. */ () => new Set(settings.task_ids ?? tasks.map(/** Read a task identity. */ (task) => task.task_id)));
  const [filter, setFilter] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const chosen = tasks.filter(/** Include only the chosen tasks. */ (task) => all || selected.has(task.task_id));
  const visible = tasks.filter(/** Match names or IDs against the search text. */ (task) => `${task.task_name} ${task.task_id}`.toLowerCase().includes(filter.toLowerCase()));

  /** Load one group without replacing the original save token or pending edits on failure. */
  async function chooseSource(id: string | null) {
    setBusy(true); setError(undefined);
    try {
      const result = id ? await fetchLeaderboardSettings(benchmarkId, undefined, id) : settings;
      const nextTasks = id ? result.run_groups.find(/** Find the requested task list. */ (group) => group.group_id === id)?.tasks ?? [] : result.tasks;
      if (id && nextTasks.length === 0) throw new Error("This run group is unavailable. Reload settings to choose another source.");
      setGroupTasks(nextTasks); setSourceGroup(id); setAll(true);
      setSourceVersion(id ? result.run_groups.find(/** Read the selected source token. */ (group) => group.group_id === id)?.version ?? null : null);
      setSelected(new Set(nextTasks.map(/** Read a task identity. */ (task) => task.task_id)));
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(false); }
  }

  /** Save and refresh current scores before dismissing the settings panel. */
  async function save() {
    if (readOnly) return;
    setBusy(true); setError(undefined);
    try {
      await saveLeaderboardSettings(benchmarkId, {
        version: settings.version,
        taskIds: all ? null : chosen.map(/** Read a task identity. */ (task) => task.task_id),
        sourceGroupId: sourceGroup,
        ignoreTaskVersions: ignoreVersions,
        sourceVersion,
      });
      // The parent closes before refreshing; TanStack cancellation and default invalidation absorb query errors.
      await onSaved();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally { setBusy(false); }
  }

  return <div className="space-y-3 border border-border-soft p-4" aria-label="Leaderboard settings">
    <h3>Leaderboard tasks</h3>
    {settings.source_unavailable && <p role="alert">The saved task source is unavailable to you. Choose a task source to replace it.</p>}
    <p className="text-sm text-muted">Choose a task source, then include all its tasks or a subset. Scores use matching attempts across benchmark runs; selecting a source does not limit evidence to that run group.</p>
    <fieldset disabled={busy || readOnly} className="space-y-2">
      <legend className="sr-only">Task selection</legend>
      <label className="block">Task source <select aria-label="Leaderboard task source" value={sourceGroup ?? ""} onChange={/** Load the selected source's task choices. */ (event) => void chooseSource(event.target.value || null)}>
        <option value="">Current benchmark tasks</option>
        {settings.run_groups.map(/** Label a run group by date, ID and size. */ (group) => <option key={group.group_id} value={group.group_id}>Run {group.group_id.slice(0, 8)} · {new Date(group.created_at).toLocaleString()} · {group.task_count ?? group.tasks.length} tasks</option>)}
      </select></label>
      <label className="block">Task versions <select aria-label="Task version matching" value={ignoreVersions ? "any" : "exact"} onChange={/** Choose whether task versions must match. */ (event) => setIgnoreVersions(event.target.value === "any")}>
        <option value="exact">Exact versions from task source</option>
        <option value="any">Any version</option>
      </select></label>
      {ignoreVersions && <p className="text-sm text-muted">Combine versions of each task in the same namespace. Model, harness and reasoning settings remain separate.</p>}

      <label className="block"><input type="radio" name="leaderboard-mode" checked={all} onChange={/** Follow current benchmark membership. */ () => setAll(true)} /> {sourceGroup ? "All tasks in this run group" : "All current tasks"}</label>
      <label className="block"><input type="radio" name="leaderboard-mode" checked={!all} onChange={/** Use the explicit checklist. */ () => setAll(false)} /> Selected tasks</label>
      <p className="text-sm">{chosen.length} of {tasks.length} tasks included. {sourceGroup ? "The run group fixes the task set." : all ? "New tasks are included automatically. Removed tasks are excluded." : "New tasks are excluded until selected. Removed tasks are excluded."}</p>
      {!all && <>
        <label className="block">Find tasks <input aria-label="Find leaderboard tasks" value={filter} onChange={/** Update the checklist search. */ (event) => setFilter(event.target.value)} className="border border-field-border p-1" /></label>
        <div className="flex gap-4"><button type="button" onClick={/** Select every current task. */ () => setSelected(new Set(tasks.map(/** Read a task identity. */ (task) => task.task_id)))}>Select all tasks</button><button type="button" onClick={/** Clear the explicit selection. */ () => setSelected(new Set())}>Clear selection</button></div>
        <div role="region" aria-label="Selectable leaderboard tasks" tabIndex={0} className="max-h-72 space-y-2 overflow-y-auto border border-border-soft p-2">
          {visible.map(/** Render one exact task version. */ (task) => <label key={task.task_id} className="block">
            <input type="checkbox" checked={selected.has(task.task_id)} onChange={/** Toggle one task while retaining all other choices. */ (event) => {
              const next = new Set(selected);
              if (event.target.checked) next.add(task.task_id); else next.delete(task.task_id);
              setSelected(next);
            }} /> {task.task_name} <span className="text-xs text-muted">{task.task_digest.slice(7, 19)}</span>
          </label>)}
          {visible.length === 0 && <p>No matching tasks.</p>}
        </div>
        {chosen.length === 0 && <p>Select at least one task.</p>}
      </>}
    </fieldset>
    {settings.archived && <p>This benchmark is archived; settings are read-only.</p>}
    {error && <div role="alert">{error} <button disabled={busy} onClick={onReload}>Reload settings</button></div>}
    <div className="flex gap-4">
      <button disabled={busy || readOnly || (chosen.length === 0 && (!all || sourceGroup !== null))} onClick={/** Submit the current edit snapshot. */ () => void save()}>{busy ? "Saving…" : "Save and recalculate"}</button>
      <button disabled={busy} onClick={onCancel}>Cancel</button>
    </div>
  </div>;
}

/** Fetch task choices only while settings are open, independently of score reads. */
export function LeaderboardSettingsPanel({ benchmarkId, devUserId, canEdit = true, onSaved, onClose }: {
  benchmarkId: string; devUserId: string; canEdit?: boolean; onSaved: () => Promise<void>; onClose: () => void;
}) {
  const query = useQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(devUserId, benchmarkId), "settings"],
    queryFn: /** Fetch choices with cancellation. */ ({ signal }) => fetchLeaderboardSettings(benchmarkId, signal),
    refetchOnWindowFocus: false,
    staleTime: 0,
  });
  const [reload, setReload] = useState(0);
  const [opened, setOpened] = useState<LeaderboardSettings>();
  const settings = opened ?? (query.isSuccess && query.isFetchedAfterMount ? query.data : undefined);
  if (!opened && settings) setOpened(settings);
  if (!settings) {
    if (query.isError && query.isFetchedAfterMount) return <div role="alert">{query.error.message} <button onClick={/** Retry loading settings. */ () => void query.refetch()}>Try settings again</button><button onClick={onClose}>Cancel</button></div>;
    return <p>Loading leaderboard settings…</p>;
  }
  return <SelectionForm key={reload} benchmarkId={benchmarkId} settings={settings} canEdit={canEdit} onCancel={onClose} onSaved={onSaved} onReload={/** Replace edits only when an explicit reload succeeds. */ async () => {
    const result = await query.refetch();
    if (result.isSuccess) {
      setOpened(result.data);
      setReload(/** Advance the form generation. */ (value) => value + 1);
    }
  }} />;
}
