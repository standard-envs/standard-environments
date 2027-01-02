"use client";

import { useEffect, useRef, useState } from "react";
import { LeaderboardTable } from "./leaderboard-table";
import { type BenchmarkLeaderboardPage } from "@/data/custom-benchmark-leaderboard";
import { type GroupOwnerKind } from "@/data/leaderboard-group-owners";
import { effortLabel, levelNotRequested } from "@/lib/effort-label";
import { previewModelGroups, saveModelGroupSettings, type ModelGroup, type ModelGroupAudience, type ModelGroupSettings, type ModelGroupSummary, type ModelGroupWrite } from "@/data/leaderboard-model-groups";
import { buttonVariants } from "@/components/ui/button";

/** Shared button look for the model-group editor and the group bar. */
export const PRIMARY = buttonVariants({ variant: "primary" });
/** Action Soft, for an action that is not the one save. */
export const SECONDARY = buttonVariants({ variant: "secondary" });
/** Quiet, for Close, Keep and Cancel. */
export const GHOST = buttonVariants({ variant: "ghost" });
/** The gray utility fill, for Reload. */
export const UTILITY = buttonVariants();
/** The soft fill that opens a delete confirmation. */
export const DANGER_SOFT = buttonVariants({ variant: "danger-soft" });
/** The destructive fill, for the confirmation itself. */
export const DANGER = buttonVariants({ variant: "danger" });
const INPUT = "input w-full text-sm font-normal text-text";
const FIELD = "flex min-w-0 flex-col gap-1 text-xs font-medium text-muted";
const SECTION = "text-xs font-semibold uppercase tracking-wide text-faint";

/** An identity's effort as an option names it: the level its runs ran at, marked when the group did not request it. */
function optionEffort(item: { reasoning_effort: string | null; effective_reasoning_effort?: string | null }): string {
  if (item.reasoning_effort == null) return "No reasoning setting";
  const shown = { reasoningEffort: item.reasoning_effort, effectiveReasoningEffort: item.effective_reasoning_effort };
  return levelNotRequested(shown) ? `${effortLabel(shown)} (not requested)` : effortLabel(shown);
}

/** Default to visible families only for an available setup that has never been saved. */
export function isNewModelGroupSettings(settings: ModelGroupSummary): boolean {
  return settings.settings_id == null && !settings.unavailable && !settings.task_ids.length && !settings.groups.length;
}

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
export function ModelGroupEditor({ settings: liveSettings, accessGeneration, evidenceGeneration, canEdit, initialGroup, missingGroup = false, benchmarkId, ownerKind, audience, onSaved, onClose, onReload }: {
  settings: ModelGroupSettings; accessGeneration: number; evidenceGeneration: string; canEdit: boolean; initialGroup?: ModelGroup; missingGroup?: boolean; benchmarkId: string; ownerKind: GroupOwnerKind; audience: ModelGroupAudience;
  onSaved: () => Promise<void>; onClose: () => void; onReload: () => Promise<void>;
}) {
  const [settings] = useState(liveSettings);
  const [taskIds, setTaskIds] = useState(isNewModelGroupSettings(settings) ? settings.tasks.map(/** Capture current task families on the first save. */ (task) => task.task_id) : settings.task_ids);
  const [group, setGroup] = useState(initialGroup);
  // Judged once at opening, as the draft and its token are, so a later save cannot take an open draft away.
  const [removed] = useState(missingGroup);
  const [harnessName, setHarnessName] = useState("");
  const [harnessVersion, setHarnessVersion] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const previewGeneration = JSON.stringify([accessGeneration, evidenceGeneration]);
  const [preview, setPreview] = useState<{ page: BenchmarkLeaderboardPage; generation: string }>();
  const currentGeneration = useRef(previewGeneration);
  useEffect(/** Ignore preview responses requested before an access transition or successful evidence refresh. */ () => { currentGeneration.current = previewGeneration; }, [previewGeneration]);
  const mounted = useRef(false);
  useEffect(/** Scope save completion to this editor's mounted lifetime, including effect replay. */ () => {
    mounted.current = true;
    return /** Prevent a retired editor from closing its replacement. */ () => { mounted.current = false; };
  }, []);
  const section = useRef<HTMLElement>(null);
  useEffect(/** Bring a newly opened form into view once; its scroll margin keeps the fixed bar from covering it. */ () => { section.current?.scrollIntoView?.({ block: "start" }); }, []);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const canSave = canEdit && liveSettings.editable && !liveSettings.archived && liveSettings.tasks.length > 0;
  const existing = settings.groups.some(/** Identify whether this draft replaces a saved group. */ (item) => item.group_id === group?.group_id);
  const identities = [...settings.models];
  if (group?.model_provider && group.model_name && !identities.some(/** Retain an exact identity absent from observed choices. */ (item) => item.model_provider === group.model_provider && item.model_name === group.model_name && item.reasoning_effort === group.reasoning_effort)) identities.push(group);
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
      if (action === "preview") {
        const generation = previewGeneration;
        const page = await previewModelGroups(ownerKind, benchmarkId, audience, body);
        if (generation === currentGeneration.current) setPreview({ page, generation });
      }
      else { await saveModelGroupSettings(ownerKind, benchmarkId, audience, body); await onSaved(); if (mounted.current) onClose(); }
    } catch (failure) { setError(failure instanceof Error ? failure.message : "Could not save model groups."); }
    finally { setBusy(false); }
  }

  /** Update a draft field and discard a preview based on older rules. */
  function update(patch: Partial<ModelGroup>) { setGroup(/** Merge edited fields into the current draft. */ (current) => current ? { ...current, ...patch } : current); setPreview(undefined); }

  /** Remove a harness when its final allowed version is unchecked. */
  function toggleHarness(name: string, version: string, checked: boolean) {
    if (!group) return;
    const versions = checked ? [...new Set([...(group.harness_versions[name] ?? []), version])] : (group.harness_versions[name] ?? []).filter(/** Drop the unchecked explicit version. */ (item) => item !== version);
    const harnesses = { ...group.harness_versions };
    if (versions.length) harnesses[name] = versions; else delete harnesses[name];
    update({ harness_versions: harnesses });
  }

  /** Add one explicit harness version and clear its entry fields. */
  function addHarnessVersion() {
    const name = harnessName.trim(); const version = harnessVersion.trim();
    if (!name || !version) return;
    toggleHarness(name, version, true);
    setHarnessName(""); setHarnessVersion("");
  }

  const harnessEntries = Object.entries({ ...settings.harness_versions, ...Object.fromEntries(Object.entries(group?.harness_versions ?? {}).map(/** Keep previously allowed versions editable after a catalog change. */ ([name, versions]) => [name, [...new Set([...(settings.harness_versions[name] ?? []), ...versions])]])) });

  if (removed) return <p role="alert" className="flex flex-wrap items-center gap-3 rounded-lg border border-err/40 bg-err-dim px-3 py-2 text-sm text-text">This group was removed. Choose another group from the refreshed list. <button type="button" className={GHOST} onClick={onClose}>Close editor</button></p>;
  return <section ref={section} aria-label={group ? "Model group editor" : "Model group tasks"} className="scroll-mt-24 space-y-5 rounded-lg border border-accent/40 bg-panel p-4">
    <header className="flex flex-wrap items-start justify-between gap-3">
      <div className="max-w-prose space-y-1">
        <h3 className="text-sm font-semibold text-text">{group ? existing ? "Edit model group" : "Create model group" : "Shared tasks"}</h3>
        <p className="text-[13px] leading-relaxed text-muted">Every model group uses the same selected task families. New task or harness versions require an explicit edit. Matching runs contribute automatically across days.</p>
      </div>
      <button type="button" disabled={busy} onClick={onClose} className={GHOST}>Close editor</button>
    </header>
    <fieldset disabled={!canSave || busy} className="min-w-0 space-y-5 disabled:opacity-70">
      <legend className="sr-only">Model group settings</legend>
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className={SECTION}>Shared tasks ({taskIds.length})</h4>
          <button type="button" className={SECONDARY} onClick={/** Explicitly capture all task families currently available. */ () => { setTaskIds(liveSettings.tasks.map(/** Select each currently visible task family. */ (task) => task.task_id)); setPreview(undefined); }}>Select all current tasks</button>
        </div>
        <div className="grid max-h-48 gap-x-4 gap-y-1 overflow-auto rounded-lg border border-border-soft bg-panel p-2 sm:grid-cols-2">{liveSettings.tasks.map(/** Render one selectable task family. */ (task) => <label key={task.task_id} className="flex items-center gap-2 rounded px-1.5 py-1 text-sm text-text hover:bg-elev2"><input type="checkbox" className="accent-[var(--accent)]" checked={taskIds.includes(task.task_id)} onChange={/** Update shared task membership. */ (event) => { setTaskIds(event.target.checked ? [...taskIds, task.task_id] : taskIds.filter(/** Remove the unchecked task family. */ (id) => id !== task.task_id)); setPreview(undefined); }} /> {task.task_name}</label>)}</div>
      </div>
      {group && <>
        <div className="space-y-3 border-t border-border-soft pt-5">
          <h4 className={SECTION}>Model</h4>
          <label className={FIELD}>Group name <input aria-label="Group name" className={INPUT} value={group.name} onChange={/** Rename this dedicated group. */ (event) => update({ name: event.target.value })} /></label>
          <label className={FIELD}>Model and reasoning <select aria-label="Model and reasoning" className={INPUT} value={identityIndex} onChange={/** Choose exactly one provider, model and reasoning tuple. */ (event) => { const { model_provider, model_name, reasoning_effort } = identities[Number(event.target.value)]; update({ model_provider, model_name, reasoning_effort }); }}><option value={-1} disabled>Enter an exact identity below</option>{identities.map(/** Display all parts of the exact identity, including absent reasoning. */ (item, index) => <option key={index} value={index}>{item.model_provider} / {item.model_name} · {optionEffort(item)}</option>)}</select></label>
          <p className="text-xs text-faint">Choose an observed model above or enter an exact identity below. Leave reasoning blank for no reasoning setting.</p>
          <div className="grid gap-3 sm:grid-cols-3">
            <label className={FIELD}>Model provider <input aria-label="Model provider" className={INPUT} value={group.model_provider} onChange={/** Set the exact provider, including providers without observed runs. */ (event) => update({ model_provider: event.target.value })} /></label>
            <label className={FIELD}>Model name <input aria-label="Model name" className={INPUT} value={group.model_name} onChange={/** Set the exact model, including models without observed runs. */ (event) => update({ model_name: event.target.value })} /></label>
            <label className={FIELD}>Reasoning setting (optional) <input aria-label="Reasoning setting (optional)" className={INPUT} value={group.reasoning_effort ?? ""} onChange={/** Map an empty reasoning field to the absent setting. */ (event) => update({ reasoning_effort: event.target.value || null })} /></label>
          </div>
        </div>
        <div className="space-y-3 border-t border-border-soft pt-5">
          <h4 className={SECTION}>Versions</h4>
          <div className="grid max-w-md gap-3 sm:grid-cols-2">
            <label className={FIELD}>Task version from <input aria-label="Task version from" className={INPUT} type="number" min="1" value={group.task_version_from} onChange={/** Set the inclusive lower bound. */ (event) => update({ task_version_from: Number(event.target.value) })} /></label>
            <label className={FIELD}>Task version through <input aria-label="Task version through" className={INPUT} type="number" min="1" value={group.task_version_to} onChange={/** Set the inclusive upper bound. */ (event) => update({ task_version_to: Number(event.target.value) })} /></label>
          </div>
          <fieldset className="space-y-2"><legend className="mb-1 text-xs font-medium text-muted">Allowed harness versions</legend>
            {harnessEntries.map(/** Render explicit harness membership. */ ([name, versions]) => <div key={name} className="flex flex-wrap items-center gap-2"><span className="min-w-24 font-mono text-[13px] text-text">{name}</span>{versions.map(/** Render one allowed harness version. */ (version) => <label key={version} className="inline-flex items-center gap-1.5 rounded-full border border-border-soft bg-panel px-2.5 py-0.5 text-xs text-text hover:border-accent"><input type="checkbox" className="accent-[var(--accent)]" aria-label={`${name} ${version}`} checked={group.harness_versions[name]?.includes(version) ?? false} onChange={/** Change only this allowed version. */ (event) => toggleHarness(name, version, event.target.checked)} /> {version}</label>)}</div>)}
            <div className="flex flex-wrap items-end gap-3 pt-1">
              <label className={FIELD}>Harness name <input aria-label="Harness name" className={INPUT} value={harnessName} onChange={/** Draft the name for an explicitly allowed harness version. */ (event) => setHarnessName(event.target.value)} /></label>
              <label className={FIELD}>Harness version <input aria-label="Harness version" className={INPUT} value={harnessVersion} onChange={/** Draft one exact allowed harness version. */ (event) => setHarnessVersion(event.target.value)} /></label>
              <button type="button" className={SECONDARY} disabled={!harnessName.trim() || !harnessVersion.trim()} onClick={addHarnessVersion}>Add allowed harness version</button>
            </div>
          </fieldset>
        </div>
      </>}
      <div className="flex flex-wrap items-center gap-2 border-t border-border-soft pt-4">
        <button type="button" className={PRIMARY} onClick={/** Persist the setup and refresh its aggregate page. */ () => void submit("save")}>Save model groups</button>
        <button type="button" className={SECONDARY} onClick={/** Preview this unsaved setup. */ () => void submit("preview")}>Preview</button>
        {existing && <button type="button" className={`${DANGER_SOFT} ml-auto`} onClick={/** Ask before removing this saved group. */ () => setConfirmDelete(true)}>Delete model group</button>}
      </div>
      {confirmDelete && <p className="flex flex-wrap items-center gap-2 rounded-lg border border-err/40 bg-err-dim px-3 py-2 text-sm text-text">Delete this model group? <button type="button" className={DANGER} onClick={/** Persist the list without the selected group. */ () => void submit("delete")}>Confirm delete model group</button><button type="button" className={GHOST} onClick={/** Keep the group and return to its draft. */ () => setConfirmDelete(false)}>Keep model group</button></p>}
    </fieldset>
    {error && <p role="alert" className="flex flex-wrap items-center gap-3 rounded-lg border border-err/40 bg-err-dim px-3 py-2 text-sm text-text">{error} <button type="button" className={UTILITY} disabled={busy} onClick={/** Reload after a concurrent settings change. */ () => void onReload()}>Reload model group settings</button></p>}
    {preview?.generation === previewGeneration && <div className="space-y-2 border-t border-border-soft pt-4"><h4 className={SECTION}>Preview</h4><LeaderboardTable rows={preview.page.items} benchmarkId={benchmarkId} ownerKind={ownerKind} modelGroups sort={[]} setSort={/** Preview keeps backend rank order. */ () => {}} /></div>}
  </section>;
}
