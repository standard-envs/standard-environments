"use client";

import { useState } from "react";
import { LeaderboardTable } from "./leaderboard-table";
import { type BenchmarkLeaderboardPage } from "@/data/custom-benchmark-leaderboard";
import { type GroupOwnerKind } from "@/data/leaderboard-group-owners";
import { previewModelGroups, saveModelGroupSettings, type ModelGroup, type ModelGroupAudience, type ModelGroupSettings, type ModelGroupWrite } from "@/data/leaderboard-model-groups";

/** Capture current allowed values once; later catalog additions require an explicit edit. */
export function newModelGroup(settings: ModelGroupSettings): ModelGroup {
  return {
    group_id: crypto.randomUUID(), name: `Model group ${settings.groups.length + 1}`,
    model_provider: settings.models[0]?.model_provider ?? "", model_name: settings.models[0]?.model_name ?? "",
    reasoning_effort: settings.models[0]?.reasoning_effort ?? null,
    task_version_from: settings.task_versions.length ? Math.min(...settings.task_versions) : 1, task_version_to: settings.task_versions.length ? Math.max(...settings.task_versions) : 1,
    harness_versions: Object.fromEntries(Object.entries(settings.harness_versions).map(/** Copy every currently allowed harness version. */ ([name, versions]) => [name, [...versions]])),
  };
}

/** Save shared task membership and the complete dedicated group list using one version token. */
export function ModelGroupEditor({ settings: initialSettings, initialGroup, benchmarkId, ownerKind, audience, onSaved, onClose, onReload }: {
  settings: ModelGroupSettings; initialGroup?: ModelGroup; benchmarkId: string; ownerKind: GroupOwnerKind; audience: ModelGroupAudience;
  onSaved: () => Promise<void>; onClose: () => void; onReload: () => Promise<void>;
}) {
  const [settings] = useState(initialSettings);
  const [taskIds, setTaskIds] = useState(settings.task_ids.length || settings.groups.length ? settings.task_ids : settings.tasks.map(/** Capture current task families on the first save. */ (task) => task.task_id));
  const [group, setGroup] = useState(initialGroup);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [preview, setPreview] = useState<BenchmarkLeaderboardPage>();
  const [confirmDelete, setConfirmDelete] = useState(false);
  const canSave = settings.editable && !settings.archived && settings.tasks.length > 0;
  const existing = settings.groups.some(/** Identify whether this draft replaces a saved group. */ (item) => item.group_id === group?.group_id);
  const identities = [...settings.models];
  if (group && !identities.some(/** Retain a saved exact identity that no longer appears in choices. */ (item) => item.model_provider === group.model_provider && item.model_name === group.model_name && item.reasoning_effort === group.reasoning_effort)) identities.push(group);
  const identityIndex = group ? identities.findIndex(/** Select the full model and reasoning tuple. */ (item) => item.model_provider === group.model_provider && item.model_name === group.model_name && item.reasoning_effort === group.reasoning_effort) : -1;

  /** Prepare a single setup write, preserving every other saved group. */
  function payload(remove = false): ModelGroupWrite {
    const groups = settings.groups.flatMap(/** Preserve saved order when replacing or removing the edited group. */ (item) => group && item.group_id === group.group_id ? remove ? [] : [group] : [item]);
    if (group && !existing && !remove) groups.push(group);
    return { version: settings.version, task_ids: taskIds, groups };
  }

  /** Keep backend validation and optimistic conflicts visible with the unsaved draft intact. */
  async function submit(action: "save" | "preview" | "delete") {
    setBusy(true); setError(undefined);
    try {
      const body = payload(action === "delete");
      if (!body.task_ids.length) throw new Error("Select at least one task.");
      if (group && action !== "delete" && (!group.name.trim() || !group.model_provider || !group.model_name || group.task_version_from > group.task_version_to || !Object.values(group.harness_versions).some(/** Require an explicit allowed harness version. */ (versions) => versions.length))) throw new Error("Choose a name, exact model, inclusive task version range and at least one harness version.");
      if (action === "preview") setPreview(await previewModelGroups(ownerKind, benchmarkId, audience, body));
      else { await saveModelGroupSettings(ownerKind, benchmarkId, audience, body); await onSaved(); onClose(); }
    } catch (failure) { setError(failure instanceof Error ? failure.message : "Could not save model groups."); }
    finally { setBusy(false); }
  }

  /** Update a draft field and discard a preview based on older rules. */
  function update(patch: Partial<ModelGroup>) { setGroup(/** Merge edited fields into the current draft. */ (current) => current ? { ...current, ...patch } : current); setPreview(undefined); }

  /** Remove a harness when its final allowed version is unchecked. */
  function toggleHarness(name: string, version: string, checked: boolean) {
    if (!group) return;
    const versions = checked ? [...(group.harness_versions[name] ?? []), version] : (group.harness_versions[name] ?? []).filter(/** Drop the unchecked explicit version. */ (item) => item !== version);
    const harnesses = { ...group.harness_versions };
    if (versions.length) harnesses[name] = versions; else delete harnesses[name];
    update({ harness_versions: harnesses });
  }

  return <section aria-label={group ? "Model group editor" : "Model group tasks"} className="space-y-3 rounded border border-border-soft p-3">
    <h3>{group ? existing ? "Edit model group" : "Create model group" : "Shared tasks"}</h3>
    <p className="text-sm text-muted">Every model group uses the same selected task families. New task or harness versions require an explicit edit. Matching runs contribute automatically across days.</p>
    <fieldset disabled={!canSave || busy} className="space-y-2">
      <legend>Shared tasks ({taskIds.length})</legend>
      <button type="button" onClick={/** Explicitly capture all task families currently available. */ () => { setTaskIds(settings.tasks.map(/** Select each currently visible task family. */ (task) => task.task_id)); setPreview(undefined); }}>Select all current tasks</button>
      <div className="max-h-48 overflow-auto">{settings.tasks.map(/** Render one selectable task family. */ (task) => <label key={task.task_id} className="block"><input type="checkbox" checked={taskIds.includes(task.task_id)} onChange={/** Update shared task membership. */ (event) => { setTaskIds(event.target.checked ? [...taskIds, task.task_id] : taskIds.filter(/** Remove the unchecked task family. */ (id) => id !== task.task_id)); setPreview(undefined); }} /> {task.task_name}</label>)}</div>
      {group && <>
        <label className="block">Group name <input aria-label="Group name" value={group.name} onChange={/** Rename this dedicated group. */ (event) => update({ name: event.target.value })} /></label>
        <label className="block">Model and reasoning <select aria-label="Model and reasoning" value={identityIndex} onChange={/** Choose exactly one provider, model and reasoning tuple. */ (event) => update(identities[Number(event.target.value)])}>{identities.map(/** Display all parts of the exact identity, including absent reasoning. */ (item, index) => <option key={index} value={index}>{item.model_provider} / {item.model_name} · {item.reasoning_effort ?? "No reasoning setting"}</option>)}</select></label>
        <div className="flex gap-3">
          <label>Task version from <input aria-label="Task version from" type="number" min="1" value={group.task_version_from} onChange={/** Set the inclusive lower bound. */ (event) => update({ task_version_from: Number(event.target.value) })} /></label>
          <label>Task version through <input aria-label="Task version through" type="number" min="1" value={group.task_version_to} onChange={/** Set the inclusive upper bound. */ (event) => update({ task_version_to: Number(event.target.value) })} /></label>
        </div>
        <fieldset><legend>Allowed harness versions</legend>{Object.entries({ ...settings.harness_versions, ...Object.fromEntries(Object.entries(group.harness_versions).map(/** Keep previously allowed versions editable after a catalog change. */ ([name, versions]) => [name, [...new Set([...(settings.harness_versions[name] ?? []), ...versions])]])) }).map(/** Render explicit harness membership. */ ([name, versions]) => <div key={name}>{name}{versions.map(/** Render one allowed harness version. */ (version) => <label key={version} className="ml-3"><input type="checkbox" aria-label={`${name} ${version}`} checked={group.harness_versions[name]?.includes(version) ?? false} onChange={/** Change only this allowed version. */ (event) => toggleHarness(name, version, event.target.checked)} /> {version}</label>)}</div>)}</fieldset>
      </>}
      <div className="flex gap-3"><button onClick={/** Preview this unsaved setup. */ () => void submit("preview")}>Preview</button><button onClick={/** Persist the setup and refresh its aggregate page. */ () => void submit("save")}>Save model groups</button>{existing && <button onClick={/** Ask before removing this saved group. */ () => setConfirmDelete(true)}>Delete model group</button>}</div>
      {confirmDelete && <p>Delete this model group? <button onClick={/** Persist the list without the selected group. */ () => void submit("delete")}>Confirm delete model group</button><button onClick={/** Keep the group and return to its draft. */ () => setConfirmDelete(false)}>Keep model group</button></p>}
    </fieldset>
    {error && <p role="alert">{error} <button disabled={busy} onClick={/** Reload after a concurrent settings change. */ () => void onReload()}>Reload model group settings</button></p>}
    <button disabled={busy} onClick={onClose}>Close editor</button>
    {preview && <div><h4>Preview</h4><LeaderboardTable rows={preview.items} benchmarkId={benchmarkId} ownerKind={ownerKind} modelGroups sort={[]} setSort={/** Preview keeps backend rank order. */ () => {}} /></div>}
  </section>;
}
