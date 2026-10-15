"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { fetchAnalyses } from "@/data/analyses-client";
import {
  customBenchmarkSource,
  fetchRunGroups,
  type RunGroup,
} from "@/data/run-groups-client";
import { qaRequest, type QaContext, type QaSession } from "@/data/task-qa-client";
import { useIdentity } from "@/lib/identity";
import { displayModelName } from "@/lib/self-hosted";
import type { TaskOption } from "./types";

/** Explicit evidence and edit selection, independent of Analyze's URL selection. */
export function EvidencePicker({
  row,
  benchmarkId,
  taskIds,
  availableTasks,
  disabled,
  saving,
  onSave,
}: {
  row: QaSession;
  benchmarkId?: string;
  taskIds: string[];
  availableTasks: TaskOption[];
  disabled: boolean;
  saving: boolean;
  onSave: (context: QaContext) => Promise<void>;
}) {
  const { identity } = useIdentity();
  const [draft, setDraft] = useState<QaContext>(row.context);
  const [filter, setFilter] = useState("");
  const [offset, setOffset] = useState(0);
  const groups = useQuery({
    queryKey: ["task-qa-runs", identity.userId, benchmarkId, offset],
    enabled: Boolean(benchmarkId),
    queryFn: ({ signal }) =>
      fetchRunGroups(
        customBenchmarkSource(benchmarkId!),
        { offset, limit: 50 },
        signal,
      ),
  });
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
  const analyses = useQuery({
    queryKey: ["task-qa-reports", identity.userId, draft.group_ids],
    queryFn: async ({ signal }) =>
      (
        await Promise.all(
          draft.group_ids.map((groupId) =>
            fetchAnalyses({ kind: "run_group", groupId }, signal),
          ),
        )
      )
        .flat()
        .filter((analysis) => analysis.status === "ready"),
  });

  /** Stage checkbox changes locally; only Apply changes expands the model's scope. */
  function toggle(field: keyof QaContext, value: string) {
    setDraft((current) => ({
      ...current,
      [field]: current[field].includes(value)
        ? current[field].filter((id) => id !== value)
        : [...current[field], value],
    }));
  }
  return (
    <details className="border-b border-border-soft p-3 text-sm">
      <summary>
        Evidence · {row.context.group_ids.length + row.context.job_ids.length}{" "}
        runs · {row.context.task_ids.length} tasks ·{" "}
        {row.context.editable_paths.length} editable prompts
      </summary>
      <fieldset
        disabled={disabled}
        className="max-h-80 space-y-3 overflow-auto py-3"
      >
        <p className="text-xs text-muted">
          Selections apply to future messages. Reports and trajectories are
          readable; only selected prompt text can be proposed for editing.
        </p>
        <p className="text-xs text-muted">
          Select tasks from the Tasks page, including tasks that cannot run yet.
        </p>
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
        {benchmarkId ? (
          <>
            <input
              aria-label="Filter runs"
              placeholder="Filter this page of runs"
              className="w-full rounded border border-border-soft bg-transparent p-2"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
            />
            {groups.data?.items
              .filter((group) =>
                label(group).toLowerCase().includes(filter.toLowerCase()),
              )
              .map((group) => (
                <label key={group.groupId} className="flex gap-2 text-xs">
                  <input
                    type="checkbox"
                    checked={draft.group_ids.includes(group.groupId)}
                    disabled={
                      group.progress.terminalCount < group.children.length
                    }
                    onChange={() => toggle("group_ids", group.groupId)}
                  />
                  <span>
                    {label(group)} · {group.progress.terminalCount}/
                    {group.children.length} completed
                  </span>
                </label>
              ))}
            <div className="flex gap-2">
              <button
                className="button-secondary"
                disabled={offset === 0}
                onClick={() => setOffset(Math.max(0, offset - 50))}
              >
                Previous runs
              </button>
              <button
                className="button-secondary"
                disabled={offset + 50 >= (groups.data?.total ?? 0)}
                onClick={() => setOffset(offset + 50)}
              >
                More runs
              </button>
            </div>
          </>
        ) : (
          <>
            <p>{taskIds.length} tasks currently selected in My Tasks.</p>
            <button
              className="button-secondary"
              onClick={() =>
                setDraft((current) => ({ ...current, task_ids: taskIds }))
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
        <details>
          <summary>
            Allow prompt proposals ({draft.editable_paths.length} selected)
          </summary>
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
        </details>
        {groups.error || analyses.error ? (
          <p role="alert">{groups.error?.message ?? analyses.error?.message}</p>
        ) : null}
        <button
          className="button-primary"
          disabled={analyses.isFetching || Boolean(analyses.error)}
          onClick={() =>
            void onSave({
              task_ids: draft.task_ids,
              job_ids: draft.job_ids,
              group_ids: draft.group_ids,
              editable_paths: draft.editable_paths,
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

/** The run's recorded model and harness distinguish otherwise identical run names. */
function label(group: RunGroup) {
  return `${new Date(group.createdAt).toLocaleString()} · ${group.targets.map((target) => `${displayModelName(target.modelName) ?? target.harness} ${target.reasoningEffort ?? ""}`).join(", ")} · ${group.groupId.slice(0, 8)}`;
}

