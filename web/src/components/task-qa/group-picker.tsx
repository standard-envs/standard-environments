"use client";

import { useQuery } from "@tanstack/react-query";
import {
  qaRequest,
  qaEvidenceChoicesKey,
  type QaContext,
  type QaEvidenceFilter,
} from "@/data/task-qa-client";
import { fetchLeaderboardGroupsSummary } from "@/data/custom-benchmark-leaderboard";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { useIdentity } from "@/lib/identity";
import { displayModelName } from "@/lib/self-hosted";
import { useEffect, useRef } from "react";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";

import { MAX_SELECTED_RUNS, MAX_SELECTED_EXECUTION_IDENTITIES, emptyFilter, executionContext, clearRunEvidence, filterExecutions, rowIdentityCount, type EvidenceChoices } from "./evidence-selection";

/** Show shared named groups first, with optional model, harness and run choices. */
export function GroupPicker({
  benchmarkId,
  draft,
  onChange,
  allowOversizedDraft = false,
}: {
  benchmarkId: string;
  draft: QaContext;
  onChange: (next: QaContext) => void;
  allowOversizedDraft?: boolean;
}) {
  const { identity } = useIdentity();
  const navigation = useLeaderboardGroupSelection(identity.userId, benchmarkId);
  const catalog = useQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(identity.userId, benchmarkId), "groups-summary"],
    queryFn: /** Read the saved-group catalog shared with Leaderboard and Analyze. */ ({ signal }) => fetchLeaderboardGroupsSummary(benchmarkId, signal),
    refetchOnWindowFocus: false,
  });
  const query = useQuery({
    queryKey: [...qaEvidenceChoicesKey(identity.userId, benchmarkId), catalog.data?.groups],
    enabled: catalog.isSuccess,
    queryFn: ({ signal }) =>
      qaRequest<EvidenceChoices>(
        `/benchmarks/${benchmarkId}/evidence-choices`,
        "GET",
        undefined,
        signal,
      ),
    refetchOnWindowFocus: false,
  });
  const loading = catalog.isPending || (!catalog.error && query.isPending);
  const selectionRunLimit = allowOversizedDraft ? Infinity : query.data?.max_selected_runs;
  const selectionIdentityLimit = allowOversizedDraft ? Infinity : query.data?.max_selected_execution_identities;
  const error = catalog.error ?? query.error;
  const retry = catalog.error ? catalog.refetch : query.refetch;
  const filter = draft.evidence_filter ?? { ...emptyFilter, comparison_id: draft.analyze_selection?.group_id ?? "" };
  const defaultGroup = catalog.data?.groups[0]?.group_id;
  const sharedGroup = navigation.groupId ?? defaultGroup;
  const initialGroup = useRef<{ id: string | null } | undefined>(undefined);
  const observedGroup = useRef<string | null | undefined>(undefined);
  const requestedGroup = useRef<string | undefined>(undefined);
  // Opening retained evidence preserves its draft; later shared-group choices stage new evidence.
  useEffect(() => {
    if (!navigation.hydrated) return;
    initialGroup.current ??= { id: navigation.groupId };
    if (observedGroup.current === undefined) {
      const initial = initialGroup.current.id ?? defaultGroup;
      if (!initial) return;
      observedGroup.current = initial;
    }
    if (observedGroup.current === sharedGroup || !query.data || !sharedGroup || catalog.isFetching || catalog.error || query.isFetching || query.error) return;
    const choice = query.data.groups.find((group) => group.id === sharedGroup);
    if (!choice) {
      if (requestedGroup.current !== sharedGroup) { requestedGroup.current = sharedGroup; void query.refetch(); }
      return;
    }
    if (choice.unavailable) return;
    observedGroup.current = sharedGroup;
    requestedGroup.current = undefined;
    if (filter.comparison_id === sharedGroup) return;
    const next = { ...emptyFilter, comparison_id: sharedGroup };
    onChange(executionContext(draft, filterExecutions(query.data, next), next, selectionRunLimit, selectionIdentityLimit));
  }, [query, catalog.isFetching, catalog.error, sharedGroup, defaultGroup, navigation.hydrated, navigation.groupId, filter.comparison_id, draft, onChange, selectionRunLimit, selectionIdentityLimit]);
  /** Apply one filter change to the loaded snapshot and clear narrower choices. */
  function change(patch: Partial<QaEvidenceFilter>) {
    if (!query.data) return;
    const changesSubset = "model" in patch || "model_keys" in patch || "task_ids" in patch;
    const next = {
      ...filter,
      ...patch,
      ...(changesSubset ? { harness: "", version: "", run_id: "" } : {}),
    };
    onChange(executionContext(
      draft, filterExecutions(query.data, next), next, selectionRunLimit,
      selectionIdentityLimit,
    ));
  }
  // An unresolved default stays undefined; its first catalog response initializes observation
  // before comparison, so clearing while that request is pending cannot restage it.
  const clear = (draft.group_ids.length > 0 || draft.job_ids.length > 0 || filter.comparison_id) && (
    <button
      onClick={() => { observedGroup.current = sharedGroup; onChange(clearRunEvidence(draft)); }}
    >
      Clear run evidence
    </button>
  );
  if (loading) return (
    <>{clear}<p role="status">Loading groups…</p></>
  );
  if (error) return (
    <>
      {clear}
      <p role="alert">
        Could not load groups: {error.message}{" "}
        <button onClick={() => void retry()}>Retry</button>
      </p>
    </>
  );
  const data = query.data!;
  const matching = filterExecutions(data, filter);
  const current = executionContext(draft, matching, filter, selectionRunLimit, selectionIdentityLimit);
  /** Compare exact frozen execution identities without depending on JSON object order. */
  function evidenceKey(context: QaContext) {
    return JSON.stringify([context.group_ids.toSorted(), context.job_ids.toSorted(), Object.entries(context.selected_jobs ?? {}).map(([id, jobs]) => [id, jobs.toSorted()]).sort(), (context.trial_ids ?? []).toSorted()]);
  }
  const hasFrozenEvidence = draft.group_ids.length > 0 || draft.job_ids.length > 0 || (draft.trial_ids?.length ?? 0) > 0;
  const retained = Boolean(filter.comparison_id && hasFrozenEvidence && evidenceKey(draft) !== evidenceKey(current));
  const activeGroup = data.groups.find((group) => group.id === sharedGroup && !group.unavailable);
  const oversized = !retained && (
    new Set(matching.map((row) => row.run_id)).size >
    (data.max_selected_runs ?? MAX_SELECTED_RUNS) ||
    rowIdentityCount(matching) >
    (data.max_selected_execution_identities ?? MAX_SELECTED_EXECUTION_IDENTITIES));
  const group = data.groups.find((group) => group.id === filter.comparison_id);
  const base = filterExecutions(data, {
    ...filter,
    model: "",
    harness: "",
    version: "",
    run_id: "",
    model_keys: null,
    task_ids: null,
  });
  const modelRows = base.filter(
    (row) => (!filter.model || row.model === filter.model) &&
      (filter.model_keys == null || filter.model_keys.includes(row.model_key ?? row.model)) &&
      (filter.task_ids == null || filter.task_ids.includes(row.task_id)),
  );
  const models = [...new Map(base.map((row) => [row.model_key ?? row.model, row])).entries()];
  const tasks = [...new Map(base.map((row) => [row.task_id,
    `${row.task_org ? `${row.task_org}/` : ""}${row.task_name}${row.task_version == null ? "" : ` · v${row.task_version}`}`,
  ])).entries()];
  const selectedModels = filter.model_keys ?? models.filter(([, row]) => !filter.model || row.model === filter.model).map(([key]) => key);
  const selectedTasks = filter.task_ids ?? tasks.map(([id]) => id);
  const harnessRows = modelRows.filter(
    (row) => !filter.harness || row.harness === filter.harness,
  );
  const versionRows = harnessRows.filter(
    (row) => !filter.version || row.version === filter.version,
  );
  const runs = [
    ...new Map(versionRows.map((row) => [row.run_id, row])).values(),
  ];
  /** Keep the selection summary grammatical for a single run or task. */
  const count = (n: number, noun: string) =>
    `${n} ${noun}${n === 1 ? "" : "s"}`;
  return (
    <div className="space-y-3">
      <label className="flex items-center gap-3">
        Group
        <select
          aria-label="Evidence group"
          value={filter.comparison_id}
          className="min-w-0 flex-1 rounded border border-border-soft bg-surface p-2"
          onChange={(event) => {
            observedGroup.current = event.target.value === "all" ? sharedGroup : event.target.value;
            if (event.target.value !== "all" && event.target.value !== sharedGroup) navigation.chooseComparison(event.target.value);
            change({ ...emptyFilter, comparison_id: event.target.value });
          }}
        >
          <option value="" disabled>
            {draft.group_ids.length ? "Current selection" : "Choose a group"}
          </option>
          {data.groups.map((g) => (
            <option key={g.id} value={g.id} disabled={g.unavailable}>
              {g.name}{g.id === filter.comparison_id && retained ? " (retained evidence)" : ""}
              {g.unavailable ? " (unavailable)" : ""}
            </option>
          ))}
        </select>
      </label>
      {clear}
      {!hasFrozenEvidence && !filter.comparison_id && activeGroup ? <button onClick={() => change({ ...emptyFilter, comparison_id: activeGroup.id })}>Use active group · {activeGroup.name}</button> : null}
      {retained ? <p role="status">Current group evidence differs. Apply keeps the retained sources shown below. <button disabled={!matching.length} onClick={() => change({})}>Update from group</button></p> : null}
      <p>
        {count(draft.group_ids.length, "run")} ·{" "}
        {count(draft.task_ids.length, "task")}
        {draft.trial_ids != null
          ? ` · ${count(draft.trial_ids.length, "trial")}`
          : ""}
      </p>
      {oversized && (
        <p role="alert">
          Select at most {data.max_selected_runs ?? MAX_SELECTED_RUNS} runs and {data.max_selected_execution_identities ?? MAX_SELECTED_EXECUTION_IDENTITIES} jobs and trials combined.
          Narrow by model, harness or individual run before applying.
        </p>
      )}
      {group && (
        <>
        <div className="grid gap-3 sm:grid-cols-2">
          <details className="min-w-0">
            <summary className="cursor-pointer">Models ({selectedModels.length}/{models.length})</summary>
            <div className="max-h-48 space-y-1 overflow-y-auto py-2">
              <div className="flex gap-3 text-xs">
                <button onClick={() => change({ model: "", model_keys: null, run_id: "" })}>All models</button>
                <button onClick={() => change({ model: "", model_keys: [], run_id: "" })}>Clear models</button>
              </div>
              {models.map(([key, row]) => (
                <label key={key} className="flex items-start gap-2 py-1 text-xs">
                  <input type="checkbox" aria-label={`Evidence model ${row.model_name ?? displayModelName(row.model) ?? row.model}${row.reasoning_effort ? ` · ${row.reasoning_effort}` : ""}${row.model_provider ? ` · ${row.model_provider}` : ""}`}
                    checked={selectedModels.includes(key)} onChange={() => change({ model: "",
                      model_keys: selectedModels.includes(key) ? selectedModels.filter((value) => value !== key) : [...selectedModels, key],
                      run_id: "" })} />
                  <span className="min-w-0 break-words">{row.model_name ?? displayModelName(row.model) ?? row.model}
                    {row.reasoning_effort ? ` · ${row.reasoning_effort}` : ""}
                    {row.model_provider ? <span className="block text-muted">{row.model_provider}</span> : null}
                  </span>
                </label>
              ))}
            </div>
          </details>
          <details className="min-w-0">
            <summary className="cursor-pointer">Tasks ({selectedTasks.length}/{tasks.length})</summary>
            <div className="max-h-48 space-y-1 overflow-y-auto py-2">
              <div className="flex gap-3 text-xs">
                <button onClick={() => change({ task_ids: null, run_id: "" })}>All tasks</button>
                <button onClick={() => change({ task_ids: [], run_id: "" })}>Clear tasks</button>
              </div>
              {tasks.map(([id, name]) => (
                <label key={id} className="flex items-start gap-2 py-1 text-xs">
                  <input type="checkbox" checked={selectedTasks.includes(id)}
                    onChange={() => change({ task_ids: selectedTasks.includes(id)
                      ? selectedTasks.filter((value) => value !== id) : [...selectedTasks, id], run_id: "" })} />
                  <span className="min-w-0 break-words">{name}</span>
                </label>
              ))}
            </div>
          </details>
        </div>
        <details>
          <summary className="cursor-pointer">Harness and run</summary>
          <div className="grid gap-3 py-3 sm:grid-cols-2">
            <label>
              Harness{" "}
              <select
                aria-label="Evidence harness"
                value={filter.harness}
                onChange={(event) =>
                  change({
                    harness: event.target.value,
                    version: "",
                    run_id: "",
                  })
                }
              >
                <option value="">All harnesses</option>
                {[...new Set(modelRows.map((row) => row.harness))].map(
                  (harness) => (
                    <option key={harness}>{harness}</option>
                  ),
                )}
              </select>
            </label>
            <label>
              Harness version{" "}
              <select
                aria-label="Evidence harness version"
                value={filter.version}
                onChange={(event) =>
                  change({ version: event.target.value, run_id: "" })
                }
              >
                <option value="">All versions</option>
                {[...new Set(harnessRows.map((row) => row.version))].map(
                  (version) => (
                    <option key={version}>{version}</option>
                  ),
                )}
              </select>
            </label>
            <label>
              Run{" "}
              <select
                aria-label="Evidence run"
                value={filter.run_id}
                onChange={(event) => change({ run_id: event.target.value })}
              >
                <option value="">All matching runs</option>
                {runs.map((run, i) => (
                  <option
                    key={run.run_id}
                    value={run.run_id}
                    title={run.run_id}
                  >
                    {new Date(run.created_at).toLocaleString()} · Run {i + 1}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <button
            onClick={() =>
              change({ ...emptyFilter, comparison_id: filter.comparison_id })
            }
          >
            Use whole group
          </button>
        </details>
        </>
      )}
      {group && draft.group_ids.length === 0 && (
        <p role="status">
          No executions match. Choose another group or clear run evidence before
          applying.
        </p>
      )}
      {filter.comparison_id && !group && (
        <p role="alert">
          This saved group is unavailable. Your applied evidence is unchanged;
          choose another group.
        </p>
      )}
      <p className="text-xs text-muted">
        Includes completed, failed and cancelled executions. Apply selection
        freezes these sources for the chat.
      </p>
    </div>
  );
}
