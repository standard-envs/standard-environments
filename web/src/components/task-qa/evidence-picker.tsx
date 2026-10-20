"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { fetchAnalyses } from "@/data/analyses-client";
import {
  qaRequest,
  type QaContext,
  type QaSession,
} from "@/data/task-qa-client";
import { useIdentity } from "@/lib/identity";
import { GroupPicker } from "./group-picker";
import { MAX_SELECTED_RUNS, MAX_SELECTED_EXECUTION_IDENTITIES, executionIdentityCount, taskScope, clearRunEvidence } from "./evidence-selection";
import type { TaskOption } from "./types";
import type { QaAnalyzeHandoff } from "@/data/task-qa-analyze";
import { AnalyzeSelection } from "./analyze-selection";

/** Explicit evidence and edit selection, independent of Analyze's URL selection. */
export function EvidencePicker({
  row,
  benchmarkId,
  taskIds,
  availableTasks,
  disabled,
  saving,
  onSave,
  analyze,
  initiallyOpen = false,
}: {
  row: QaSession;
  benchmarkId?: string;
  taskIds: string[];
  availableTasks: TaskOption[];
  disabled: boolean;
  saving: boolean;
  onSave: (context: QaContext) => Promise<void>;
  analyze?: QaAnalyzeHandoff;
  initiallyOpen?: boolean;
}) {
  const { identity } = useIdentity();
  const [draft, setDraft] = useState<QaContext>(row.context);
  const [promptTouched, setPromptTouched] = useState(false);
  const promptSelectionChanged = row.context.prompt_selection !== undefined &&
    JSON.stringify(row.context.prompt_selection) !== JSON.stringify(draft.prompt_selection);
  // Touched baselines stay frozen until Apply succeeds or the user explicitly reloads.
  if (promptSelectionChanged && !promptTouched) {
    setDraft({ ...draft, editable_paths: row.context.editable_paths, prompt_selection: row.context.prompt_selection });
  }
  /** Replace prompt choices with the saved selection while preserving other staged evidence. */
  function reloadPromptSelection() {
    setDraft((current) => ({ ...current, editable_paths: row.context.editable_paths, prompt_selection: row.context.prompt_selection }));
    setPromptTouched(false);
  }
  const [offset, setOffset] = useState(0);
  const taskRuns = useQuery({
    queryKey: [
      "task-qa-task-runs",
      identity.userId,
      row.session_id,
      row.context_revision,
      offset,
    ],
    enabled: !benchmarkId,
    queryFn: ({ signal }) =>
      qaRequest<{
        items: {
          job_id: string;
          task_id: string;
          status: string;
          created_at: string;
        }[];
        next_offset: number | null;
      }>(
        `/sessions/${row.session_id}/task-runs?offset=${offset}`,
        "GET",
        undefined,
        signal,
      ),
  });
  const prompts = useQuery({
    queryKey: [
      "task-qa-prompts",
      identity.userId,
      row.session_id,
      row.context_revision,
    ],
    queryFn: ({ signal }) =>
      qaRequest<{ path: string }[]>(
        `/sessions/${row.session_id}/prompts`,
        "GET",
        undefined,
        signal,
      ),
  });
  /** Compare selector values after database JSON objects reorder their keys. */
  function selectionKey(context?: QaContext) {
    const selected = context?.analyze_selection;
    return selected ? JSON.stringify([selected.group_id, selected.partition_id, selected.revision, [...selected.candidate_ids].sort(), selected.baseline_id, selected.evidence_digest, [...selected.analysis_ids].sort()]) : "";
  }
  const oversized = draft.group_ids.length > MAX_SELECTED_RUNS ||
    executionIdentityCount(draft) > MAX_SELECTED_EXECUTION_IDENTITIES;
  const analyses = useQuery({
    queryKey: ["task-qa-reports", identity.userId, draft.group_ids],
    enabled: !oversized,
    queryFn: async ({ signal }) => {
      const reports = [];
      for (let offset = 0; offset < draft.group_ids.length; offset += 4) {
        signal.throwIfAborted();
        const page = await Promise.all(
          draft.group_ids.slice(offset, offset + 4).map((groupId) =>
            fetchAnalyses({ kind: "run_group", groupId }, signal),
          ),
        );
        reports.push(...page.flat());
      }
      return reports.filter((analysis) => analysis.status === "ready");
    },
  });

  /** Stage checkbox changes locally; only Apply changes expands the model's scope. */
  function toggle(
    field:
      | "task_ids"
      | "group_ids"
      | "job_ids"
      | "analysis_ids"
      | "editable_paths",
    value: string,
  ) {
    if (field === "editable_paths") setPromptTouched(true);
    setDraft((current) => {
      const values = current[field].includes(value)
        ? current[field].filter((id) => id !== value)
        : [...current[field], value];
      return { ...current, ...(field === "editable_paths" || !current.analyze_selection ? {} : { analyze_selection: null, analyze_snapshot: undefined }), ...(field === "task_ids" ? taskScope(current, values) : { [field]: values }) };
    });
  }
  // React writes `open` only when the prop changes; native summary toggles survive rerenders.
  return (
    <details open={initiallyOpen} className="border-b border-border-soft p-4 text-sm">
      <summary>
        Evidence · {row.context.group_ids.length + row.context.job_ids.length}{" "}
        runs · {row.context.task_ids.length} tasks ·{" "}
        {row.context.analysis_ids.length} reports
      </summary>
      <fieldset disabled={disabled} className="space-y-3 py-3">
        <p className="text-xs text-muted">
          Runs, tasks and reports are attached evidence. Changes stay here until
          Apply selection; previous messages keep their saved sources.
        </p>
        <AnalyzeSelection context={row.context} />
        {analyze?.data && selectionKey(analyze.data) !== selectionKey(row.context) ? <div className="space-y-2 rounded border border-border-soft p-3">
          <p>Current Analyze selection · updates future messages.</p>
          <AnalyzeSelection context={analyze.data} />
          {/* taskScope preserves saved editable_paths when prompt_selection is present; the Analyze regression covers both values. */}
          <button className="button-secondary" disabled={saving || analyze.isFetching} onClick={() => void onSave({ ...analyze.data!, ...taskScope(row.context, analyze.data!.task_ids), prompt_selection: row.context.prompt_selection })}>Update from Analyze</button>
        </div> : null}
        {analyze?.error ? <p role="alert">{analyze.error.message} <button onClick={() => void analyze.refetch()}>Retry Analyze selection</button></p> : null}
        {benchmarkId ? (
          <GroupPicker
            benchmarkId={benchmarkId}
            draft={draft}
            onChange={setDraft}
          />
        ) : (
          <>
            {(draft.group_ids.length > 0 || draft.job_ids.length > 0) && (
              <button onClick={() => setDraft(clearRunEvidence(draft))}>Clear run evidence</button>
            )}
            <p>{taskIds.length} tasks currently selected in My Tasks.</p>
            <button
              className="button-secondary"
              onClick={() =>
                setDraft((current) => ({ ...current, ...taskScope(current, taskIds) }))
              }
            >
              Use selected tasks
            </button>
            {taskRuns.data?.items.map((run) => (
              <label key={run.job_id} className="flex gap-2 text-xs">
                <input
                  type="checkbox"
                  checked={draft.job_ids.includes(run.job_id)}
                  onChange={() => toggle("job_ids", run.job_id)}
                />
                {run.created_at} · {run.status} · {run.job_id.slice(0, 8)}
              </label>
            ))}
            <div className="flex gap-2">
              <button
                className="button-secondary"
                disabled={offset === 0}
                onClick={() => setOffset(Math.max(0, offset - 50))}
              >
                Previous task runs
              </button>
              <button
                className="button-secondary"
                disabled={!taskRuns.data?.next_offset}
                onClick={() => setOffset(taskRuns.data?.next_offset ?? 0)}
              >
                More task runs
              </button>
            </div>
          </>
        )}
        {!benchmarkId || !draft.evidence_filter?.comparison_id ? <details>
          <summary>Tasks ({draft.task_ids.length} selected)</summary>
          {availableTasks.map((task) => (
            <label key={task.id} className="flex gap-2 text-xs">
              <input
                type="checkbox"
                checked={draft.task_ids.includes(task.id)}
                onChange={() => toggle("task_ids", task.id)}
              />
              {task.title}
            </label>
          ))}
        </details> : null}
        <details>
          <summary>
            Analysis reports ({draft.analysis_ids.length} selected)
          </summary>
          {analyses.data?.map((analysis) => (
            <label key={analysis.analysisId} className="flex gap-2 text-xs">
              <input
                type="checkbox"
                checked={draft.analysis_ids.includes(analysis.analysisId)}
                onChange={() => toggle("analysis_ids", analysis.analysisId)}
              />
              Report: {analysis.producer} · {analysis.createdAt}
            </label>
          ))}
        </details>
        <details>
          <summary>
            Prompt proposal access ({draft.editable_paths.length} files)
          </summary>
          <p className="py-2 text-xs text-muted">{benchmarkId ? "Uses your Prompts selections. Apply selection saves these choices for future messages and conversations." : "Allow proposals for these prompt files."} Skill refinements use the skill files below.</p>
          {promptTouched && promptSelectionChanged ? <div role="status" className="space-y-2 py-2">
            <p>Prompts changed elsewhere. Reloading replaces your staged prompt choices and keeps your other evidence changes.</p>
            <button type="button" className="button-secondary" disabled={saving} onClick={reloadPromptSelection}>Reload prompt selection</button>
          </div> : null}
          {prompts.data?.map((prompt) => (
            <label key={prompt.path} className="flex gap-2 py-1 text-xs">
              <input
                type="checkbox"
                checked={draft.editable_paths.includes(prompt.path)}
                onChange={() => toggle("editable_paths", prompt.path)}
              />
              <span className="break-all">{prompt.path}</span>
            </label>
          ))}
          {prompts.error ? <p role="alert">{prompts.error.message}</p> : null}
          {prompts.data?.length === 0 ? <p>No executable prompt files are available for this selection.</p> : null}
        </details>
        {oversized && (
          <p role="alert">
            Select at most {MAX_SELECTED_RUNS} runs and {MAX_SELECTED_EXECUTION_IDENTITIES} jobs and trials combined; narrow or clear run evidence.
          </p>
        )}
        {analyses.error ? <p role="alert">{analyses.error?.message}</p> : null}
        <button
          className="button-primary"
          disabled={
            oversized ||
            analyses.isFetching ||
            Boolean(analyses.error) ||
            Boolean(
              draft.evidence_filter?.comparison_id &&
                draft.group_ids.length === 0,
            )
          }
          onClick={() =>
            void onSave({
              selected_jobs: draft.selected_jobs,
              trial_ids: draft.trial_ids,
              evidence_filter: draft.evidence_filter,
              analyze_selection: draft.analyze_selection,
              task_ids: draft.task_ids,
              job_ids: draft.job_ids,
              group_ids: draft.group_ids,
              editable_paths: draft.editable_paths,
              ...(draft.prompt_selection === undefined ? {} : { prompt_selection: draft.prompt_selection }),
              analysis_ids: draft.analysis_ids.filter((id) =>
                analyses.data?.some((analysis) => analysis.analysisId === id),
              ),
            })
          }
        >
          {saving ? "Saving selection…" : "Apply selection"}
        </button>
      </fieldset>
    </details>
  );
}
