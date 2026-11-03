import type { QaContext, QaEvidenceFilter } from "@/data/task-qa-client";

// Compatibility default for retained sessions; fresh inventory publishes this server limit.
export const MAX_SELECTED_RUNS = 100;
export const MAX_SELECTED_EXECUTION_IDENTITIES = 500;

export interface EvidenceExecution {
  run_id: string;
  created_at: string;
  job_id: string;
  task_id: string;
  task_name: string;
  task_org?: string;
  task_version?: number;
  trial_id: string | null;
  model: string;
  model_key?: string | null;
  model_name?: string | null;
  model_provider?: string | null;
  reasoning_effort?: string | null;
  harness: string;
  version: string;
  status: string;
}
export interface EvidenceChoices {
  max_selected_runs?: number;
  max_selected_execution_identities?: number;
  groups: {
    id: string;
    name: string;
    unavailable: boolean;
    choices: number[];
    /** Model groups lists each saved group here; its ticks are part ids in `model_keys`. */
    parts?: { id: string; name: string; choices: number[] }[] | null;
  }[];
  executions: EvidenceExecution[];
}
export const emptyFilter: QaEvidenceFilter = {
  comparison_id: "",
  model: "",
  harness: "",
  version: "",
  run_id: "",
  model_keys: null,
  task_ids: null,
};

/** Narrow a saved group's executions without changing its comparison settings. */
export function filterExecutions(
  data: EvidenceChoices,
  filter: QaEvidenceFilter,
) {
  const group = data.groups.find((group) => group.id === filter.comparison_id);
  const parts = group?.parts;
  const ticked = parts && filter.model_keys != null
    ? new Set(parts.filter((part) => filter.model_keys!.includes(part.id)).flatMap((part) => part.choices))
    : null;
  return (group?.choices ?? [])
    .filter((index) => !ticked || ticked.has(index))
    .map((index) => data.executions[index])
    .filter(
      (row) =>
        (!filter.model || row.model === filter.model) &&
        (parts || filter.model_keys == null || filter.model_keys.includes(row.model_key ?? row.model)) &&
        (filter.task_ids == null || filter.task_ids.includes(row.task_id)) &&
        (!filter.harness || row.harness === filter.harness) &&
        (!filter.version || row.version === filter.version) &&
        (!filter.run_id || row.run_id === filter.run_id),
    );
}

/** Count distinct jobs and trials, including repeated executions across runs. */
export function executionIdentityCount(context: QaContext): number {
  return new Set([
    ...context.job_ids,
    ...Object.values(context.selected_jobs ?? {}).flat(),
  ]).size + new Set(context.trial_ids ?? []).size;
}

/** Preserve task and prompt choices while removing execution and report evidence. */
export function clearRunEvidence(context: QaContext): QaContext {
  return { ...context, group_ids: [], job_ids: [], analysis_ids: [],
    selected_jobs: null, trial_ids: null, evidence_filter: null,
    ...(context.analyze_selection ? { analyze_selection: null, analyze_snapshot: undefined } : {}) };
}

/** Drop stale editing permissions only when the task scope changes. */
export function taskScope(context: QaContext, taskIds: string[]) {
  const unchanged = new Set(context.task_ids).size === new Set(taskIds).size &&
    taskIds.every((id) => context.task_ids.includes(id));
  return { task_ids: taskIds, editable_paths: unchanged ? context.editable_paths : [] };
}

/** Measure execution work independently of the number of containing runs. */
export function rowIdentityCount(rows: EvidenceExecution[]) {
  return new Set(rows.map((row) => row.job_id)).size +
    new Set(rows.flatMap((row) => row.trial_id ? [row.trial_id] : [])).size;
}

/** Freeze exact job and trial identities when a user stages a group or drill-down. */
export function executionContext(
  context: QaContext,
  rows: EvidenceExecution[],
  filter: QaEvidenceFilter,
  limit = MAX_SELECTED_RUNS,
  executionLimit = MAX_SELECTED_EXECUTION_IDENTITIES,
): QaContext {
  if (new Set(rows.map((row) => row.run_id)).size > limit ||
      rowIdentityCount(rows) > executionLimit) rows = [];
  const jobs: Record<string, string[]> = {};
  for (const row of rows)
    jobs[row.run_id] = [...new Set([...(jobs[row.run_id] ?? []), row.job_id])];
  // Apply copies request fields explicitly; staged server snapshots are never resubmitted.
  return {
    ...context,
    ...(context.analyze_selection ? { analyze_selection: null, analyze_snapshot: undefined } : {}),
    evidence_filter: filter,
    selected_jobs: jobs,
    group_ids: Object.keys(jobs),
    ...(rows.length
      ? taskScope(context, [...new Set(rows.map((row) => row.task_id))])
      : {}),
    job_ids: [],
    analysis_ids: [],
    trial_ids: [
      ...new Set(rows.flatMap((row) => (row.trial_id ? [row.trial_id] : []))),
    ],
  };
}
