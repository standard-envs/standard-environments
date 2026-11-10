"use client";

import { useId, useState, type ReactNode } from "react";
import { type ModelGroup, type ModelGroupSummary } from "@/data/leaderboard-model-groups";
import { isNewModelGroupSettings, PRIMARY, SECONDARY } from "./leaderboard-model-group-editor";
import { effortLabel } from "@/lib/effort-label";

type Props = {
  settings: ModelGroupSummary; writable: boolean; editorOpen: boolean; children?: ReactNode;
  /** The effort each group's row shows on the page, by group id; a group not on it reads its request. */
  shown?: ReadonlyMap<string, string>;
  onCreate: () => void; onEditTasks: () => void; onEditGroup: (group: ModelGroup) => void; onDuplicate: (group: ModelGroup) => void;
};

/** Summarize a group's saved allowed harness versions on one line. */
function harnessSummary(group: ModelGroup): string {
  return Object.entries(group.harness_versions).map(/** Summarize the saved allowed versions for this harness. */ ([name, versions]) => `${name}: ${versions.join(", ")}`).join(" · ");
}

/** Hold setup, task selection and group rules behind one explicit control; open by default
 *  only while no group exists or the saved tasks are unavailable and need replacing. */
export function ModelGroupManager({ settings, writable, editorOpen, children, shown, onCreate, onEditTasks, onEditGroup, onDuplicate }: Props) {
  const panelId = useId();
  const empty = settings.groups.length === 0;
  // A click holds only while both reasons for the default are unchanged; a first group saved or tasks lost resets it.
  const reason = `${empty}:${settings.unavailable}`;
  const [chosen, setChosen] = useState<{ open: boolean; over: string }>();
  const open = editorOpen || (chosen?.over === reason ? chosen.open : empty || settings.unavailable);
  const taskCount = isNewModelGroupSettings(settings) ? settings.task_count : settings.task_ids.length;
  return <div className="space-y-3">
    <button type="button" aria-expanded={open} aria-controls={panelId} disabled={editorOpen} onClick={/** Show or hide the management panel. */ () => setChosen({ open: !open, over: reason })} className={`${SECONDARY} gap-2`}>
      <span aria-hidden className={`inline-block text-[10px] transition-transform ${open ? "rotate-90" : ""}`}>▶</span>
      Manage model groups
      <span className="rounded-full bg-accent-dim px-1.5 font-mono text-[11px] text-accent">{settings.groups.length}</span>
    </button>
    {open && <div id={panelId} role="region" aria-label="Manage model groups" className="space-y-5 rounded-lg border border-border-soft bg-panel p-4">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="max-w-prose space-y-1.5">
          <p className="text-sm text-text">Shared tasks: {taskCount}{isNewModelGroupSettings(settings) ? " current tasks selected when setup is first saved" : " selected"}</p>
          <p className="text-[13px] leading-relaxed text-muted">All groups share one task selection. Ranked groups completed every selected task; partial groups and groups with no attempts stay unranked. Matching runs contribute across days within the saved inclusive task version range and allowed harness versions.</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button type="button" disabled={!writable} onClick={onCreate} className={PRIMARY}>Create model group</button>
          <button type="button" disabled={!writable} onClick={onEditTasks} className={SECONDARY}>Edit shared tasks</button>
        </div>
      </div>
      <section aria-label="Model group rules" className="space-y-2">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-faint">Model group rules ({settings.groups.length})</h3>
        {settings.groups.length > 0 && <ul className="divide-y divide-border-soft overflow-hidden rounded-lg border border-border-soft">{settings.groups.map(/** Show every group's saved identity and closed allowed-value choices. */ (group) => <li key={group.group_id} className="flex flex-wrap items-center justify-between gap-3 bg-elev px-3 py-2.5">
          <div className="min-w-0 space-y-0.5 [overflow-wrap:anywhere]">
            <p className="text-sm text-text"><strong className="font-semibold">{group.name}</strong> · <span className="font-mono text-[13px] text-muted">{group.model_provider} / {group.model_name}</span> · <span className="text-muted">{group.reasoning_effort == null ? "No reasoning setting" : shown?.get(group.group_id) ?? effortLabel({ reasoningEffort: group.reasoning_effort })}</span></p>
            <p className="text-xs text-faint">Task versions v{group.task_version_from}–v{group.task_version_to} inclusive · {harnessSummary(group)}</p>
          </div>
          <div className="flex gap-2">
            <button type="button" disabled={!writable} aria-label={`Edit ${group.name}`} onClick={/** Edit this saved group using the current setup token. */ () => onEditGroup(group)} className={SECONDARY}>Edit group</button>
            <button type="button" disabled={!writable} aria-label={`Duplicate ${group.name}`} onClick={/** Copy the exact saved rules with a new independent identity. */ () => onDuplicate(group)} className={SECONDARY}>Duplicate group</button>
          </div>
        </li>)}</ul>}
      </section>
      {children}
    </div>}
  </div>;
}
