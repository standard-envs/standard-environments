"use client";

import { useQuery } from "@tanstack/react-query";
import { OrgSlot, rawTitle } from "@/components/task-label";
import { usePersonNames } from "@/data/person-names-hooks";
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
import { useGroupingChoice } from "@/components/leaderboard-model-groups";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";

/** The evidence group that lists the saved model groups. */
const MODELS = GROUPING_ROWS.models.choiceId;

import { MAX_SELECTED_RUNS, emptyFilter, executionContext, clearRunEvidence, filterExecutions, type EvidenceChoices } from "./evidence-selection";
import { effortLabel } from "@/lib/effort-label";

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
  // The same grouping Analyze and the Leaderboard open on: the remembered choice, else the setup's opening view.
  const { models: groupingModels, chooseGrouping } = useGroupingChoice({ benchmarkId, devUserId: identity.userId ?? "", ownerKind: "custom" });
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
  const error = catalog.error ?? query.error;
  const people = usePersonNames((query.data?.executions ?? []).flatMap((row) => (row.task_org ? [row.task_org] : [])));
  const retry = catalog.error ? catalog.refetch : query.refetch;
  const filter = draft.evidence_filter ?? { ...emptyFilter, comparison_id: draft.analyze_selection?.group_id ?? "" };
  const defaultGroup = catalog.data?.groups[0]?.group_id;
  // A benchmark with saved model groups opens on them when the page's grouping is Model groups.
  const hasModelGroups = Boolean(query.data?.groups.some((group) => group.id === MODELS && !group.unavailable));
  const opensOnModels = hasModelGroups && groupingModels === true;
  const sharedGroup = opensOnModels ? MODELS : navigation.groupId ?? defaultGroup;
  const initialGroup = useRef<{ id: string | null } | undefined>(undefined);
  const observedGroup = useRef<string | null | undefined>(undefined);
  const requestedGroup = useRef<string | undefined>(undefined);
  // Opening retained evidence preserves its draft; later shared-group choices stage new evidence.
  useEffect(() => {
    if (!navigation.hydrated) return;
    initialGroup.current ??= { id: navigation.groupId };
    if (observedGroup.current === undefined) {
      if (!query.data || (hasModelGroups && groupingModels === undefined)) return;
      const initial = opensOnModels ? MODELS : initialGroup.current.id ?? defaultGroup;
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
    onChange(executionContext(draft, filterExecutions(query.data, next), next, selectionRunLimit));
  }, [query, opensOnModels, hasModelGroups, groupingModels, catalog.isFetching, catalog.error, sharedGroup, defaultGroup, navigation.hydrated, navigation.groupId, filter.comparison_id, draft, onChange, selectionRunLimit]);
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
  const current = executionContext(draft, matching, filter, selectionRunLimit);
  /** Compare exact frozen execution identities without depending on JSON object order. */
  function evidenceKey(context: QaContext) {
    return JSON.stringify([context.group_ids.toSorted(), context.job_ids.toSorted(), Object.entries(context.selected_jobs ?? {}).map(([id, jobs]) => [id, jobs.toSorted()]).sort(), (context.trial_ids ?? []).toSorted()]);
  }
  const hasFrozenEvidence = draft.group_ids.length > 0 || draft.job_ids.length > 0 || (draft.trial_ids?.length ?? 0) > 0;
  const retained = Boolean(filter.comparison_id && hasFrozenEvidence && evidenceKey(draft) !== evidenceKey(current));
  const activeGroup = data.groups.find((group) => group.id === sharedGroup && !group.unavailable);
  const oversized = !retained &&
    new Set(matching.map((row) => row.run_id)).size > (data.max_selected_runs ?? MAX_SELECTED_RUNS);
  const group = data.groups.find((group) => group.id === filter.comparison_id);
  const parts = group?.parts ?? null;
  const base = filterExecutions(data, {
    ...filter,
    model: "",
    harness: "",
    version: "",
    run_id: "",
    model_keys: null,
    task_ids: null,
  });
  const modelRows = filterExecutions(data, { ...filter, harness: "", version: "", run_id: "" });
  const models = [...new Map(base.map((row) => [row.model_key ?? row.model, row])).entries()].map(([key, row]) => {
    const name = `${row.model_name ?? displayModelName(row.model) ?? row.model}${row.reasoning_effort ? ` · ${effortLabel({ reasoningEffort: row.reasoning_effort })}` : ""}`;
    return { key, name, provider: row.model_provider, label: `Evidence model ${name}${row.model_provider ? ` · ${row.model_provider}` : ""}`, model: row.model };
  });
  // Model groups lists its saved groups where other groups list the models their executions ran.
  const choices = parts ? parts.map((part) => ({ key: part.id, name: part.name, provider: null, label: `Evidence model group ${part.name}`, model: "" })) : models;
  // Review: `name` is only drawn (no filter or search reads it), so a node here needs no second component.
  const tasks = [...new Map(base.map((row) => [row.task_id, {
    title: row.task_org ? rawTitle(row.task_org, row.task_name, people.data) : undefined,
    name: <>{row.task_org ? <><OrgSlot org={row.task_org} people={people.data} />/</> : ""}{row.task_name}{row.task_version == null ? "" : ` · v${row.task_version}`}</>,
  }])).entries()];
  const selectedModels = filter.model_keys ?? choices.filter((choice) => parts || !filter.model || choice.model === filter.model).map((choice) => choice.key);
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
            const value = event.target.value;
            observedGroup.current = value === "all" ? sharedGroup : value;
            // The group chosen here is the grouping the Leaderboard and Analyze then follow.
            if (value === MODELS && groupingModels !== true) chooseGrouping("models");
            else if (value !== "all" && value !== MODELS && hasModelGroups && groupingModels !== false) chooseGrouping("standard");
            if (value !== "all" && value !== MODELS && value !== sharedGroup) navigation.chooseComparison(value);
            change({ ...emptyFilter, comparison_id: value });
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
          Select at most {data.max_selected_runs ?? MAX_SELECTED_RUNS} runs.
          Narrow by model, harness or individual run before applying.
        </p>
      )}
      {group && (
        <>
        <div className="grid gap-3 sm:grid-cols-2">
          <details className="min-w-0">
            <summary className="cursor-pointer">Models ({selectedModels.length}/{choices.length})</summary>
            <div className="max-h-48 space-y-1 overflow-y-auto py-2">
              <div className="flex gap-3 text-xs">
                <button onClick={() => change({ model: "", model_keys: null, run_id: "" })}>All models</button>
                <button onClick={() => change({ model: "", model_keys: [], run_id: "" })}>Clear models</button>
              </div>
              {choices.map((choice) => (
                <label key={choice.key} className="flex items-start gap-2 py-1 text-xs">
                  <input type="checkbox" aria-label={choice.label}
                    checked={selectedModels.includes(choice.key)} onChange={() => change({ model: "",
                      model_keys: selectedModels.includes(choice.key) ? selectedModels.filter((value) => value !== choice.key) : [...selectedModels, choice.key],
                      run_id: "" })} />
                  <span className="min-w-0 break-words">{choice.name}
                    {choice.provider ? <span className="block text-muted">{choice.provider}</span> : null}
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
              {tasks.map(([id, { name, title }]) => (
                <label key={id} className="flex items-start gap-2 py-1 text-xs" title={title}>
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
