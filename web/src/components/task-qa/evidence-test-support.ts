import { createHash } from "node:crypto";
import type { QaEvidenceFilter } from "@/data/task-qa-client";
import { MAX_SELECTED_RUNS, emptyFilter, filterExecutions, type EvidenceChoices } from "./evidence-selection";

/** Convert a fixture inventory to the metadata returned by the catalog endpoint. */
export function evidenceGroups(inventory: EvidenceChoices) {
  return { max_selected_runs: inventory.max_selected_runs ?? 100, groups: inventory.groups.map((group) => ({
    id: group.id, name: group.name, unavailable: group.unavailable,
    parts: group.parts?.map(({ id, name }) => ({ id, name })) ?? null,
  })) };
}

/** Project legacy parity fixtures to the scoped preview contract used by the picker. */
export function evidencePreview(inventory: EvidenceChoices, body: unknown) {
  const { filter, include_selection = true, run_offset = 0 } = body as { filter: QaEvidenceFilter; include_selection?: boolean; run_offset?: number };
  const group = inventory.groups.find((item) => item.id === filter.comparison_id);
  if (!group || group.unavailable) return {
    max_selected_runs: MAX_SELECTED_RUNS, unavailable: true, models: [], parts: null, tasks: [], harnesses: [], versions: [], runs: [],
    selected_run: null, runs_total: 0, runs_next_offset: null, run_count: 0, task_count: 0, job_count: 0,
    trial_count: 0, oversized: false, selection_digest: null, selection: null,
  };
  const base = filterExecutions(inventory, { ...emptyFilter, comparison_id: filter.comparison_id });
  const subset = filterExecutions(inventory, { ...filter, harness: "", version: "", run_id: "" });
  const versions = subset.filter((row) => !filter.harness || row.harness === filter.harness);
  const runRows = versions.filter((row) => !filter.version || row.version === filter.version);
  const matching = filterExecutions(inventory, filter);
  const jobs: Record<string, string[]> = {};
  for (const row of matching) jobs[row.run_id] = [...new Set([...(jobs[row.run_id] ?? []), row.job_id])];
  const groupIds = Object.keys(jobs);
  const trials = [...new Set(matching.flatMap((row) => row.trial_id ? [row.trial_id] : []))];
  const taskIds = [...new Set(matching.map((row) => row.task_id))];
  const sortedJobs = Object.fromEntries(Object.entries(jobs).sort(([a], [b]) => a.localeCompare(b)).map(([id, values]) => [id, [...values].sort()]));
  const digest = createHash("sha256").update(JSON.stringify({ group_ids: [...groupIds].sort(), selected_jobs: sortedJobs, trial_ids: [...trials].sort() })).digest("hex");
  const runs = [...new Map(runRows.map((row) => [row.run_id, row])).values()]
    .map((row, index) => ({ run_id: row.run_id, created_at: row.created_at, index: index + 1 }));
  const page = runs.slice(run_offset, run_offset + 50);
  const limit = inventory.max_selected_runs ?? 100;
  return {
    max_selected_runs: limit, unavailable: !group || group.unavailable,
    models: group?.parts ? [] : [...new Map(base.map((row) => [row.model_key ?? row.model, {
      key: row.model_key ?? row.model, model: row.model, model_name: row.model_name ?? null,
      model_provider: row.model_provider ?? null, reasoning_effort: row.reasoning_effort ?? null,
    }])).values()],
    parts: group?.parts?.map(({ id, name }) => ({ id, name })) ?? null,
    tasks: [...new Map(base.map((row) => [row.task_id, { task_id: row.task_id, task_org: row.task_org ?? "", task_name: row.task_name, task_version: row.task_version ?? 1 }])).values()],
    harnesses: [...new Set(subset.map((row) => row.harness))], versions: [...new Set(versions.map((row) => row.version))],
    runs: page, selected_run: runs.find((run) => run.run_id === filter.run_id && !page.some((item) => item.run_id === run.run_id)) ?? null,
    runs_total: runs.length, runs_next_offset: run_offset + 50 < runs.length ? run_offset + 50 : null,
    run_count: groupIds.length, task_count: taskIds.length, job_count: new Set(matching.map((row) => row.job_id)).size,
    trial_count: trials.length, oversized: groupIds.length > limit, selection_digest: group ? `sha256:${digest}` : null,
    selection: include_selection && groupIds.length > 0 && groupIds.length <= limit ? { group_ids: groupIds, selected_jobs: jobs, trial_ids: trials, task_ids: taskIds } : null,
  };
}
