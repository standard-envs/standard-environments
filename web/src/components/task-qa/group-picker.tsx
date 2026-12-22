"use client";

import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { OrgSlot, rawTitle } from "@/components/task-label";
import { usePersonNames } from "@/data/person-names-hooks";
import {
  qaRequest,
  qaEvidenceChoicesKey,
  qaEvidenceCapacity,
  qaEvidenceGroups,
  qaEvidenceSelectionPage,
  type QaContext,
  type QaEvidenceFilter,
  type QaEvidenceSelection,
} from "@/data/task-qa-client";
import { fetchLeaderboardGroupsSummary } from "@/data/custom-benchmark-leaderboard";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { useIdentity } from "@/lib/identity";
import { displayModelName } from "@/lib/self-hosted";
import { useEffect, useRef, useState } from "react";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";
import { useGroupingChoice } from "@/components/leaderboard-model-groups";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";

/** The evidence group that lists the saved model groups. */
const MODELS = GROUPING_ROWS.models.choiceId;

import { MAX_SELECTED_RUNS, emptyFilter, clearRunEvidence, selectionContext, selectionDigest } from "./evidence-selection";
import { effortLabel } from "@/lib/effort-label";

/** Show shared named groups first, with optional model, harness and run choices. */
export function GroupPicker({
  benchmarkId,
  draft,
  onChange,
  onPendingChange,
  onBlockedChange,
  onPreviewChange,
}: {
  benchmarkId: string;
  draft: QaContext;
  onChange: (next: QaContext) => void;
  onPendingChange?: (pending: boolean) => void;
  onBlockedChange?: (blocked: boolean) => void;
  onPreviewChange?: (preview: QaEvidenceSelection | null) => void;
}) {
  const { identity } = useIdentity();
  const navigation = useLeaderboardGroupSelection(identity.userId, benchmarkId);
  // Analyze and Leaderboard share the choice when it was made under this opening setup.
  const { models: groupingModels, chooseGrouping } = useGroupingChoice({ benchmarkId, devUserId: identity.userId ?? "", ownerKind: "custom" });
  const catalog = useQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(identity.userId, benchmarkId), "groups-summary"],
    queryFn: /** Read the saved-group catalog shared with Leaderboard and Analyze. */ ({ signal }) => fetchLeaderboardGroupsSummary(benchmarkId, signal),
    refetchOnWindowFocus: false,
  });
  const groups = useQuery({
    queryKey: [...qaEvidenceChoicesKey(identity.userId, benchmarkId), "groups", catalog.data?.groups],
    enabled: catalog.isSuccess,
    queryFn: ({ signal }) => qaEvidenceGroups(benchmarkId, signal, qaRequest),
    refetchOnWindowFocus: false,
  });
  const savedFilter = { ...emptyFilter, comparison_id: draft.analyze_selection?.group_id ?? "", ...draft.evidence_filter };
  const [filter, setFilter] = useState<QaEvidenceFilter>(savedFilter);
  const staging = useRef(false);
  const [digest, setDigest] = useState<string | null>(null);
  /** Keep controls mounted while narrowing one group, without showing another group's facets. */
  function keepSameGroup<T>(previous: T, previousQuery: { queryKey: readonly unknown[] } | undefined): T | undefined {
    const previousFilter = previousQuery?.queryKey[4] as QaEvidenceFilter | undefined;
    return previousFilter?.comparison_id === filter.comparison_id ? previous : undefined;
  }
  const full = useInfiniteQuery({
    queryKey: [...qaEvidenceChoicesKey(identity.userId, benchmarkId), "selection", filter, true],
    enabled: groups.isSuccess && Boolean(filter.comparison_id),
    initialPageParam: 0,
    queryFn: async ({ signal, pageParam }) => ({ data: await qaEvidenceSelectionPage(benchmarkId, filter, true, pageParam, signal, qaRequest), capacity: false }),
    getNextPageParam: (last) => last.data.runs_next_offset ?? undefined,
    placeholderData: keepSameGroup,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const capacity = qaEvidenceCapacity(full.error);
  const facets = useInfiniteQuery({
    queryKey: [...qaEvidenceChoicesKey(identity.userId, benchmarkId), "selection", filter, false],
    enabled: groups.isSuccess && Boolean(filter.comparison_id) && capacity,
    initialPageParam: 0,
    queryFn: async ({ signal, pageParam }) => ({ data: await qaEvidenceSelectionPage(benchmarkId, filter, false, pageParam, signal, qaRequest), capacity: true }),
    getNextPageParam: (last) => last.data.runs_next_offset ?? undefined,
    placeholderData: keepSameGroup,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const query = capacity ? facets : full;
  const preview = query.data?.pages[0];
  const error = catalog.error ?? groups.error ?? query.error;
  const loading = catalog.isPending || groups.isPending || (filter.comparison_id && query.isPending);
  const people = usePersonNames((preview?.data.tasks ?? []).flatMap((row) => (row.task_org ? [row.task_org] : [])));
  const defaultGroup = catalog.data?.groups[0]?.group_id;
  // A benchmark with saved model groups opens on them when the page's grouping is Model groups.
  const hasModelGroups = Boolean(groups.data?.groups.some((group) => group.id === MODELS && !group.unavailable));
  const opensOnModels = hasModelGroups && groupingModels === true;
  const sharedGroup = opensOnModels ? MODELS : navigation.groupId ?? defaultGroup;
  const initialGroup = useRef<{ id: string | null } | undefined>(undefined);
  const observedGroup = useRef<string | null | undefined>(undefined);
  const requestedGroup = useRef<string | undefined>(undefined);
  const draftRef = useRef(draft);
  const onChangeRef = useRef(onChange);
  const pendingRef = useRef(onPendingChange);
  const blockedRef = useRef(onBlockedChange);
  const previewRef = useRef(onPreviewChange);
  useEffect(() => {
    draftRef.current = draft;
    onChangeRef.current = onChange;
    pendingRef.current = onPendingChange;
    blockedRef.current = onBlockedChange;
    previewRef.current = onPreviewChange;
  }, [draft, onChange, onPendingChange, onBlockedChange, onPreviewChange]);
  useEffect(() => {
    let active = true;
    void selectionDigest(draft).then((value) => { if (active) setDigest(value); });
    return () => { active = false; };
  }, [draft]);
  useEffect(() => {
    previewRef.current?.(catalog.error || catalog.isFetching || groups.error || groups.isFetching || full.isFetching || query.error || query.isFetching || query.isPlaceholderData ? null : preview?.data ?? null);
  }, [preview, catalog.error, catalog.isFetching, groups.error, groups.isFetching, full.isFetching, query.error, query.isFetching, query.isPlaceholderData]);
  useEffect(() => {
    if (!staging.current || !preview || catalog.isFetching || catalog.error || groups.isFetching || groups.error || !groups.isSuccess || full.isFetching || query.isFetching || query.isPlaceholderData || query.error || preview.capacity || preview.data.unavailable || preview.data.oversized) return;
    onChangeRef.current(selectionContext(draftRef.current, preview.data.selection, filter));
    staging.current = false;
    pendingRef.current?.(false);
    blockedRef.current?.(false);
  }, [preview, catalog.isFetching, catalog.error, groups.isFetching, groups.error, groups.isSuccess, full.isFetching, query.isFetching, query.isPlaceholderData, query.error, filter]);
  useEffect(() => {
    if (staging.current && !catalog.isFetching && !groups.isFetching && !full.isFetching && !query.isFetching && (catalog.error || groups.error || query.error || preview?.capacity || preview?.data.unavailable || preview?.data.oversized)) pendingRef.current?.(false);
  }, [filter, catalog.error, catalog.isFetching, groups.error, groups.isFetching, full.isFetching, query.error, query.isFetching, preview]);
  // Opening retained evidence preserves its draft; later shared-group choices stage new evidence.
  useEffect(() => {
    if (!navigation.hydrated) return;
    initialGroup.current ??= { id: navigation.groupId };
    if (observedGroup.current === undefined) {
      if (!groups.data || (hasModelGroups && groupingModels === undefined)) return;
      const initial = opensOnModels ? MODELS : initialGroup.current.id ?? defaultGroup;
      if (!initial) return;
      observedGroup.current = initial;
    }
    if (observedGroup.current === sharedGroup || !groups.data || !sharedGroup || catalog.isFetching || catalog.error || groups.isFetching || groups.error) return;
    const choice = groups.data.groups.find((group) => group.id === sharedGroup);
    if (!choice) {
      if (requestedGroup.current !== sharedGroup) { requestedGroup.current = sharedGroup; void groups.refetch(); }
      return;
    }
    if (choice.unavailable) return;
    observedGroup.current = sharedGroup;
    requestedGroup.current = undefined;
    if (filter.comparison_id === sharedGroup) return;
    const next = { ...emptyFilter, comparison_id: sharedGroup };
    staging.current = true;
    // The shared selection is an external store; its change starts a scoped preview.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setFilter(next);
    pendingRef.current?.(true);
    blockedRef.current?.(true);
  }, [groups, opensOnModels, hasModelGroups, groupingModels, catalog.isFetching, catalog.error, sharedGroup, defaultGroup, navigation.hydrated, navigation.groupId, filter.comparison_id]);
  /** Request the next filter and clear choices that depend on its subset. */
  function change(patch: Partial<QaEvidenceFilter>) {
    const changesSubset = "model" in patch || "model_keys" in patch || "task_ids" in patch;
    const next = {
      ...filter,
      ...patch,
      ...(changesSubset ? { harness: "", version: "", run_id: "" } : {}),
    };
    staging.current = true;
    setFilter(next);
    pendingRef.current?.(true);
    blockedRef.current?.(true);
  }
  /** Retry the failed read while keeping the current staged choice unapplied. */
  function retryRead() {
    if (staging.current) pendingRef.current?.(true);
    if (catalog.error) void catalog.refetch();
    else if (groups.error) void groups.refetch();
    else if (capacity && !query.error) void full.refetch();
    else void query.refetch();
  }
  // An unresolved default stays undefined; its first catalog response initializes observation
  // before comparison, so clearing while that request is pending cannot restage it.
  const clear = (draft.group_ids.length > 0 || draft.job_ids.length > 0 || filter.comparison_id) && (
    <button
      onClick={() => { observedGroup.current = sharedGroup; setFilter(emptyFilter); staging.current = false; pendingRef.current?.(false); blockedRef.current?.(false); onChange(clearRunEvidence(draft)); }}
    >
      Clear run evidence
    </button>
  );
  if (error) return (
    <>
      {clear}
      <p role="alert">
        Could not load groups: {error.message}{" "}
        <button onClick={retryRead}>Retry</button>
      </p>
    </>
  );
  if (loading) return (
    <>{clear}<p role="status">Loading groups…</p></>
  );
  const data = groups.data!;
  const selection = preview?.data;
  const runsOnly = selection?.runs_only === true;
  const hasFrozenEvidence = draft.group_ids.length > 0 || draft.job_ids.length > 0 || (draft.trial_ids?.length ?? 0) > 0;
  const retained = Boolean(!query.isPlaceholderData && filter.comparison_id && hasFrozenEvidence && selection && (digest === null || digest !== selection.selection_digest));
  const activeGroup = data.groups.find((group) => group.id === sharedGroup && !group.unavailable);
  const filterChanged = JSON.stringify(filter) !== JSON.stringify(savedFilter);
  const oversized = Boolean(selection?.oversized && (!retained || filterChanged));
  const group = data.groups.find((group) => group.id === filter.comparison_id);
  const parts = selection?.parts ?? null;
  const models = (selection?.models ?? []).map((row) => {
    const name = `${row.model_name ?? displayModelName(row.model) ?? row.model}${row.reasoning_effort ? ` · ${effortLabel({ reasoningEffort: row.reasoning_effort })}` : ""}`;
    return { key: row.key, name, provider: row.model_provider, label: `Evidence model ${name}${row.model_provider ? ` · ${row.model_provider}` : ""}`, model: row.model };
  });
  // Model groups lists its saved groups where other groups list the models their executions ran.
  const choices = parts ? parts.map((part) => ({ key: part.id, name: part.name, provider: null, label: `Evidence model group ${part.name}`, model: "" })) : models;
  // Review: `name` is only drawn (no filter or search reads it), so a node here needs no second component.
  const tasks = (selection?.tasks ?? []).map((row) => [row.task_id, {
    title: row.task_org ? rawTitle(row.task_org, row.task_name, people.data) : undefined,
    name: <>{row.task_org ? <><OrgSlot org={row.task_org} people={people.data} />/</> : ""}{row.task_name}{row.task_version == null ? "" : ` · v${row.task_version}`}</>,
  }] as const);
  const selectedModels = filter.model_keys ?? choices.filter((choice) => parts || !filter.model || choice.model === filter.model).map((choice) => choice.key);
  const selectedTasks = filter.task_ids ?? tasks.map(([id]) => id);
  const runs = query.data?.pages.flatMap((page) => page.data.runs) ?? [];
  if (selection?.selected_run && !runs.some((run) => run.run_id === selection.selected_run!.run_id)) runs.push(selection.selected_run);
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
      {query.isFetching && !query.isFetchingNextPage ? <p role="status">Loading group evidence…</p> : null}
      {!hasFrozenEvidence && !filter.comparison_id && activeGroup ? <button onClick={() => change({ ...emptyFilter, comparison_id: activeGroup.id })}>Use active group · {activeGroup.name}</button> : null}
      {retained ? <p role="status">Current group evidence differs. Apply keeps the retained sources shown below. <button disabled={!selection?.selection} onClick={() => change({})}>Update from group</button></p> : null}
      {preview?.capacity ? <p role="alert">The selection exceeds capacity. Narrow it or <button onClick={retryRead}>Retry</button>.</p> : null}
      {selection?.unavailable ? <p role="alert">This saved group is unavailable. Your applied evidence is unchanged; choose another group.</p> : null}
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
          {runsOnly ? "Choose an individual run to update group evidence." : "Narrow by model, harness or individual run to update group evidence."}
        </p>
      )}
      {group && (
        <>
        {runsOnly ? (
          <p role="status">The filter lists are too large to display. Choose a matching run or use the whole group to reset the filters.</p>
        ) : <div className="grid gap-3 sm:grid-cols-2">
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
        </div>}
        <details open={runsOnly || undefined}>
          <summary className="cursor-pointer">{runsOnly ? "Matching runs" : "Harness and run"}</summary>
          <div className="grid gap-3 py-3 sm:grid-cols-2">
            {!runsOnly && <>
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
                  {(selection?.harnesses ?? []).map(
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
                  {(selection?.versions ?? []).map(
                    (version) => (
                      <option key={version}>{version}</option>
                    ),
                  )}
                </select>
              </label>
            </>}
            <label>
              Run{" "}
              <select
                aria-label="Evidence run"
                value={filter.run_id}
                onChange={(event) => change({ run_id: event.target.value })}
              >
                <option value="">All matching runs</option>
                {runs.map((run) => (
                  <option
                    key={run.run_id}
                    value={run.run_id}
                    title={run.run_id}
                  >
                    {new Date(run.created_at).toLocaleString()} · Run {run.index}
                  </option>
                ))}
              </select>
            </label>
            {query.hasNextPage ? <button disabled={query.isFetchingNextPage} onClick={() => void query.fetchNextPage()}>Load more runs</button> : null}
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
      {group && selection && selection.run_count === 0 && (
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
