"use client";

import { useId, useState } from "react";
import { type BenchmarkLeaderboardPage, type ComparisonGroup, type GroupKind, type HarnessModels, type LeaderboardGroups } from "@/data/custom-benchmark-leaderboard";
import { GROUP_OWNERS, type GroupOwnerKind } from "@/data/leaderboard-group-owners";

type ModelPair = [string, string];

/** Whether two [provider, model] pairs name the same model. */
function samePair(a: ModelPair, b: ModelPair) { return a[0] === b[0] && a[1] === b[1]; }

/** Start a fixed comparison from currently visible task and harness choices. */
export function newComparisonGroup(settings: LeaderboardGroups, name: string): ComparisonGroup {
  return { group_id: crypto.randomUUID(), name, legacy: false, unavailable: false, task_ids: settings.tasks.map(/** Include each currently visible task family. */ (t) => t.task_id), run_group_ids: null,
    task_version_from: settings.task_versions[0] ?? 1, task_version_to: settings.task_versions.at(-1) ?? 1,
    harness_versions: settings.harness_versions, task_versions: "combine", harnesses: "combine", harness_version_mode: "combine" };
}

/** Edit a saved comparison snapshot and preview its independent partitions. */
export function LeaderboardGroupEditor({ benchmarkId, ownerKind = "custom", isAdmin = false, canEdit = true, settings: initialSettings, initial, onSaved, onClose, onReload }: {
  benchmarkId: string; ownerKind?: GroupOwnerKind; isAdmin?: boolean; settings: LeaderboardGroups; initial: ComparisonGroup;
  canEdit?: boolean; onSaved: (id: string) => Promise<void>; onClose: () => void; onReload?: () => void;
}) {
  const owner = GROUP_OWNERS[ownerKind];
  const saved = initialSettings.groups.some(/** Check whether this group already exists. */ (g) => g.group_id === initial.group_id);
  // A saved group keeps its audience; only an admin may make a new one public.
  const [kind, setKind] = useState<GroupKind>(initial.kind ?? (isAdmin ? "public" : "custom"));
  const choosesKind = ownerKind === "dataset" && isAdmin && !saved;
  const [expanded, setExpanded] = useState(true);
  const contentId = useId();
  const [settings] = useState(initialSettings);
  const readOnly = !canEdit || settings.archived;
  const [group, setGroup] = useState<ComparisonGroup>({ ...initial, run_group_ids: null, harnesses: "combine", harness_version_mode: "combine" });
  const [preview, setPreview] = useState<BenchmarkLeaderboardPage>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [filter, setFilter] = useState("");
  const versions = [...new Set([...settings.task_versions, group.task_version_from, group.task_version_to])].sort(/** Order task versions numerically. */ (a, b) => a - b);
  const models: HarnessModels = group.harness_models ?? {};
  const valid = !group.unavailable && group.name.trim() && (group.legacy || (group.task_ids.length > 0 && group.task_version_from <= group.task_version_to && Object.keys(group.harness_versions).length > 0 && Object.values(group.harness_versions).every(/** Require a version for every enabled harness. */ (v) => v.length > 0)
    && Object.values(models).every(/** Require a model in every listed version. */ (byVersion) => Object.values(byVersion).every(/** Reject an empty model list. */ (pairs) => pairs.length > 0))));

  /** Discard a preview when its pending settings change. */
  function edit(patch: Partial<ComparisonGroup>) { setGroup({ ...group, ...patch }); setPreview(undefined); }

  /** The model lists without one version's, or without a whole harness's when no version is named. */
  function modelsWithout(harness: string, version?: string): HarnessModels {
    const { [harness]: byVersion = {}, ...rest } = models;
    if (version === undefined) return rest;
    const kept = { ...byVersion }; delete kept[version];
    return Object.keys(kept).length ? { ...rest, [harness]: kept } : rest;
  }

  /** Set one harness version's model list, or remove it so every model counts. */
  function setModels(harness: string, version: string, pairs?: ModelPair[]) {
    edit({ harness_models: pairs ? { ...models, [harness]: { ...models[harness], [version]: pairs } } : modelsWithout(harness, version) });
  }

  /** Offer All models, or a pick among the models that ran on one allowed harness version. */
  function modelChoices(harness: string, version: string) {
    const listed = models[harness]?.[version];
    const offered = [...(settings.harness_models?.[harness]?.[version] ?? []), ...(listed ?? [])];
    const choices = offered.filter(/** Keep each model once. */ (pair, i) => offered.findIndex(/** Find the model's first offer. */ (other) => samePair(other, pair)) === i);
    if (!choices.length) return null;
    return <div role="group" aria-label={`Models for ${harness} ${version}`} className="ml-6 flex flex-wrap gap-4">
      <label><input type="checkbox" checked={!listed} onChange={/** Count every model, or start a list from the models that ran. */ (e) => setModels(harness, version, e.target.checked ? undefined : choices)} /> All models</label>
      {listed && choices.map(/** Render a selectable model. */ (pair) => <label key={pair.join("/")}><input type="checkbox" checked={listed.some(/** Match a listed model. */ (other) => samePair(other, pair))} onChange={/** Add or remove the model from this version's list. */ (e) => setModels(harness, version, e.target.checked ? [...listed, pair] : listed.filter(/** Keep the other listed models. */ (other) => !samePair(other, pair)))} /> {pair.join("/")}</label>)}
      {listed?.length === 0 && <p className="text-sm text-muted">Pick at least one model, or choose All models.</p>}
    </div>;
  }

  /** Submit the edited snapshot or calculate its preview without saving. */
  async function submit(save: boolean) {
    if (save && readOnly) return;
    setBusy(true); setError(undefined);
    try {
      if (save) {
        await owner.save(benchmarkId, settings, group, kind);
        await onSaved(group.group_id);
      } else setPreview(await owner.preview(benchmarkId, group, kind));
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(false); }
  }

  return <div aria-label="Comparison group settings" className="space-y-4 border border-border-soft p-4">
    <div className="flex flex-wrap items-center gap-4">
      <button type="button" aria-expanded={expanded} aria-controls={contentId} onClick={/** Hide or reveal the mounted draft without saving or discarding it. */ () => setExpanded(!expanded)}>{expanded ? "Hide group settings" : "Show group settings"}</button>
      <p className="text-sm text-muted">Hiding keeps your edits without saving.</p>
    </div>
    <div id={contentId} hidden={!expanded} className="space-y-4">
    {group.unavailable && <p role="alert">Some saved task families or runs are unavailable. Choose explicit visible settings to replace them.</p>}
    {group.unavailable && <button disabled={readOnly} onClick={/** Replace unavailable evidence with visible comparison choices. */ () => edit({ ...newComparisonGroup(settings, group.name), group_id: group.group_id })}>Choose visible comparison settings</button>}
    <h3>{saved ? "Edit group" : "Create group"}</h3>
    <fieldset disabled={busy || readOnly} className="space-y-4">
      <legend className="sr-only">Comparison group settings</legend>
      <label className="block">Group name <input aria-label="Group name" maxLength={200} value={group.name} onChange={/** Update the group name and discard its preview. */ (e) => edit({ name: e.target.value })} className="border border-border-soft p-1" /></label>
      {choosesKind && <label className="block">Who sees this group <select aria-label="Who sees this group" value={kind} onChange={/** Choose the new group's audience and discard its preview. */ (e) => { setKind(e.target.value as GroupKind); setPreview(undefined); }}><option value="public">Every signed-in user (public)</option><option value="custom">Only me (custom)</option></select></label>}
      {group.legacy ? <><p>This group preserves the existing task source, task selection and version matching. Rename it here, or choose explicit comparison settings to select allowed values.</p><button onClick={/** Convert legacy settings into explicit allowed values. */ () => edit({ ...newComparisonGroup(settings, group.name), group_id: group.group_id })}>Customize comparison</button></> : <>
        <details><summary className="cursor-pointer border border-border-soft p-2">Tasks ({group.task_ids.length} selected)</summary><p className="text-sm text-muted">Select task families across versions. The version range below applies to every selected task.</p>
          <label className="block">Find tasks <input aria-label="Find group tasks" value={filter} onChange={/** Filter the displayed task-family choices. */ (e) => setFilter(e.target.value)} /></label>
          <div className="flex gap-4"><button onClick={/** Select every visible task family. */ () => edit({ task_ids: settings.tasks.map(/** Collect the visible family identities. */ (t) => t.task_id) })}>Select all tasks</button><button onClick={/** Clear the selected task families. */ () => edit({ task_ids: [] })}>Clear tasks</button></div>
          <div role="region" aria-label="Group task families" className="max-h-60 overflow-auto space-y-1">
            {settings.tasks.filter(/** Match task namespace and name against the search. */ (t) => `${t.org}/${t.task_name}`.toLowerCase().includes(filter.toLowerCase())).map(/** Render a selectable task family and its versions. */ (task) => <label key={task.task_id} className="block"><input type="checkbox" checked={group.task_ids.includes(task.task_id)} onChange={/** Add or remove the selected task family. */ (e) => edit({ task_ids: e.target.checked ? [...group.task_ids, task.task_id] : group.task_ids.filter(/** Remove the unchecked task family. */ (id) => id !== task.task_id) })} /> {task.task_name} <span className="text-muted">{task.org} · v{task.versions.join(", v")}</span></label>)}
          </div><p>{group.task_ids.length} task families selected.</p>
        </details>
        <div className="flex flex-wrap gap-4">
          <label>Task versions From <select aria-label="Task versions From" value={group.task_version_from} onChange={/** Set the inclusive task-version lower bound. */ (e) => edit({ task_version_from: Number(e.target.value) })}>{versions.map(/** Render an available task-version lower bound. */ (v) => <option key={v} value={v}>v{v}</option>)}</select></label>
          <label>To <select aria-label="Task versions To" value={group.task_version_to} onChange={/** Set the inclusive task-version upper bound. */ (e) => edit({ task_version_to: Number(e.target.value) })}>{versions.map(/** Render an available task-version upper bound. */ (v) => <option key={v} value={v}>v{v}</option>)}</select></label>
          <label>Task version comparisons <select aria-label="Task version comparisons" value={group.task_versions} onChange={/** Choose combined or separate task revision sets. */ (e) => edit({ task_versions: e.target.value as "combine" | "separate" })}><option value="combine">Combine allowed versions</option>{owner.separateVersions && <option value="separate">Separate version sets</option>}</select></label>
        </div>
        <p className="text-sm text-muted">The inclusive range stays fixed until edited. New versions outside it are excluded.{owner.separateVersions && " Separate keeps each run’s executed task version set in its own leaderboard."}</p>
        <p className="text-sm text-muted">All runs matching these task, version and harness settings contribute automatically, including new eligible runs.</p>
        <details><summary className="cursor-pointer border border-border-soft p-2">Harnesses and versions ({Object.keys(group.harness_versions).length} selected)</summary>{Object.entries({ ...settings.harness_versions, ...Object.fromEntries(Object.entries(group.harness_versions).map(/** Keep saved harness versions among the available choices. */ ([h, v]) => [h, [...new Set([...(settings.harness_versions[h] ?? []), ...v])]])) }).map(/** Render a harness and its allowed version choices. */ ([harness, allowed]) => <fieldset key={harness} className="my-2"><legend><label><input type="checkbox" checked={harness in group.harness_versions} onChange={/** Enable or remove the harness and its versions. */ (e) => {
          const next = { ...group.harness_versions }; if (e.target.checked) next[harness] = allowed; else delete next[harness];
          edit({ harness_versions: next, ...(e.target.checked ? {} : { harness_models: modelsWithout(harness) }) });
        }} /> {harness}</label></legend><div className="ml-6 space-y-1">{allowed.map(/** Render a selectable harness version and, once allowed, its model choices. */ (version) => <div key={version}><label><input type="checkbox" disabled={!(harness in group.harness_versions)} checked={group.harness_versions[harness]?.includes(version) ?? false} onChange={/** Add or remove an allowed harness version, dropping its model list on removal. */ (e) => edit({ harness_versions: { ...group.harness_versions, [harness]: e.target.checked ? [...group.harness_versions[harness], version] : group.harness_versions[harness].filter(/** Remove the unchecked harness version. */ (v) => v !== version) }, ...(e.target.checked ? {} : { harness_models: modelsWithout(harness, version) }) })} /> {version}</label>{group.harness_versions[harness]?.includes(version) && modelChoices(harness, version)}</div>)}</div></fieldset>)}</details>
        <p className="text-sm text-muted">All checked harnesses and versions contribute to the same comparison. Runs aggregate into one row per model and reasoning setting. A version with picked models counts only those, so a model first run on it later is left out.</p>
      </>}
    </fieldset>
    {settings.archived && <p>This benchmark is archived; groups are read-only.</p>}
    {error && <p role="alert">{error} {onReload && <button disabled={busy} onClick={onReload}>Reload settings (discard edits)</button>}</p>}
    {preview && <div aria-label="Group preview" className="space-y-2"><h4>Preview · {preview.partitions.length} independent leaderboards</h4>{preview.partitions.map(/** Render a preview partition and its coverage. */ (part) => <p key={part.partition_id}>{part.label} · {part.run_group_ids.length} contributing runs · {part.covered_tasks}/{part.task_count} tasks · {part.eligible_trials} eligible attempts</p>)}<p>{preview.total} ranked configurations in the first partition.</p>{Object.entries(preview.exclusions).map(/** Render a preview exclusion count. */ ([reason, count]) => <p key={reason}>{reason}: {count}</p>)}</div>}
    <div className="flex gap-4"><button disabled={busy || !valid || group.legacy} onClick={/** Preview the edited comparison without saving. */ () => void submit(false)}>Preview comparisons</button><button disabled={busy || readOnly || !valid} onClick={/** Save the edited group and recalculate its comparison. */ () => void submit(true)}>{busy ? "Working…" : "Save group and recalculate"}</button><button disabled={busy} onClick={onClose}>Cancel</button></div>
    </div>
  </div>;
}
