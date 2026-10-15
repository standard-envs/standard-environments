"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { fetchLeaderboardSettings, saveLeaderboardSettings, type LeaderboardSettings } from "@/data/custom-benchmark-leaderboard";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";

/** Edit an exact selection against the membership token that opened this form. */
function SelectionForm({ benchmarkId, settings: initialSettings, onSaved, onCancel, onReload }: {
  benchmarkId: string; settings: LeaderboardSettings; onSaved: () => Promise<void>; onCancel: () => void; onReload: () => void;
}) {
  const [settings] = useState(initialSettings);
  const [all, setAll] = useState(settings.task_ids === null);
  const [selected, setSelected] = useState(/** Seed the saved selection once. */ () => new Set(settings.task_ids ?? settings.tasks.map(/** Read a task identity. */ (task) => task.task_id)));
  const [filter, setFilter] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const chosen = settings.tasks.filter(/** Include only the chosen tasks. */ (task) => all || selected.has(task.task_id));
  const visible = settings.tasks.filter(/** Match names or IDs against the search text. */ (task) => `${task.task_name} ${task.task_id}`.toLowerCase().includes(filter.toLowerCase()));

  /** Save and refresh current scores before dismissing the settings panel. */
  async function save() {
    setBusy(true); setError(undefined);
    try {
      await saveLeaderboardSettings(benchmarkId, settings.version, all ? null : chosen.map(/** Read a task identity. */ (task) => task.task_id));
      // The parent closes before refreshing; TanStack cancellation and default invalidation absorb query errors.
      await onSaved();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally { setBusy(false); }
  }

  return <div className="space-y-3 border border-border-soft p-4" aria-label="Leaderboard settings">
    <h3>Leaderboard tasks</h3>
    <p className="text-sm text-muted">Recalculate mean and pass@k from existing attempts for these task versions. No new runs are launched. Previous task sets remain available in history.</p>
    <fieldset disabled={busy || settings.archived} className="space-y-2">
      <legend className="sr-only">Task selection</legend>
      <label className="block"><input type="radio" name="leaderboard-mode" checked={all} onChange={/** Follow current benchmark membership. */ () => setAll(true)} /> All current tasks</label>
      <label className="block"><input type="radio" name="leaderboard-mode" checked={!all} onChange={/** Use the explicit checklist. */ () => setAll(false)} /> Selected tasks</label>
      <p className="text-sm">{chosen.length} of {settings.tasks.length} tasks included. {all ? "New tasks are included automatically." : "New tasks are excluded until selected."} Removed tasks are excluded.</p>
      {!all && <>
        <label className="block">Find tasks <input aria-label="Find leaderboard tasks" value={filter} onChange={/** Update the checklist search. */ (event) => setFilter(event.target.value)} className="border border-border-soft p-1" /></label>
        <div className="flex gap-4"><button type="button" onClick={/** Select every current task. */ () => setSelected(new Set(settings.tasks.map(/** Read a task identity. */ (task) => task.task_id)))}>Select all tasks</button><button type="button" onClick={/** Clear the explicit selection. */ () => setSelected(new Set())}>Clear selection</button></div>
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
        {chosen.length === 0 && <p>Select at least one current task, or choose All current tasks.</p>}
      </>}
    </fieldset>
    {settings.archived && <p>This benchmark is archived; settings are read-only.</p>}
    {error && <div role="alert">{error} <button disabled={busy} onClick={onReload}>Reload settings</button></div>}
    <div className="flex gap-4">
      <button disabled={busy || settings.archived || (!all && chosen.length === 0)} onClick={/** Submit the current edit snapshot. */ () => void save()}>{busy ? "Saving…" : "Save and recalculate"}</button>
      <button disabled={busy} onClick={onCancel}>Cancel</button>
    </div>
  </div>;
}

/** Fetch task choices only while settings are open, independently of score reads. */
export function LeaderboardSettingsPanel({ benchmarkId, devUserId, onSaved, onClose }: {
  benchmarkId: string; devUserId: string; onSaved: () => Promise<void>; onClose: () => void;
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
  return <SelectionForm key={reload} benchmarkId={benchmarkId} settings={settings} onCancel={onClose} onSaved={onSaved} onReload={/** Replace edits only when an explicit reload succeeds. */ async () => {
    const result = await query.refetch();
    if (result.isSuccess) {
      setOpened(result.data);
      setReload(/** Advance the form generation. */ (value) => value + 1);
    }
  }} />;
}
