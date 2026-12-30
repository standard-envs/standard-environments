"use client";

import { useQuery } from "@tanstack/react-query";
import { useCallback, useContext, useEffect, useMemo, useSyncExternalStore } from "react";
import { qaRequest, type QaAnalyzeSelection, type QaContext } from "./task-qa-client";
import { customBenchmarkKeys } from "./custom-benchmarks-hooks";
import { fetchBenchmarkLeaderboard, fetchLeaderboardGroupsSummary, pageGroupId, type BenchmarkLeaderboardPage, type BenchmarkLeaderboardRow } from "./custom-benchmark-leaderboard";
import { fetchEveryModelGroup, modelGroupKey, modelGroupScopes, type ModelGroupPage } from "./leaderboard-model-groups";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";
import { ViewShown } from "@/lib/page-reads";

/** Keep selections private to the signed-in user and benchmark. */
function key(userId: string, benchmarkId: string) { return `ge.task-qa-analyze:${userId}:${benchmarkId}`; }

/** The rows a used handoff left in the URL, recorded so they read as no new request. */
function usedKey(storageKey: string) { return `${storageKey}:used`; }

/** Selectors from Metrics whose graded attempts have yet to arrive. */
function draftKey(storageKey: string) { return `${storageKey}:pending`; }

/** The field a saved handoff's rows live in, from the JSON the handoff was saved as. */
function rowField(saved: string | null | undefined) {
  try { return GROUPING_ROWS[JSON.parse(saved ?? "null")?.grouping === "models" ? "models" : "standard"].field; } catch { return GROUPING_ROWS.standard.field; }
}

/** Compare two row lists by their rows, whatever order the URL holds them in. */
function rowsKey(rows: string[]) { return JSON.stringify([...rows].sort()); }

/** The URL field and rows a used handoff left, from its record; an older record holds Standard rows alone. */
function usedRows(raw: string | null) {
  try {
    const parsed = JSON.parse(raw || "null");
    if (parsed && !Array.isArray(parsed)) return { field: String(parsed.field), rows: rowsKey(parsed.rows ?? []) };
  } catch { /* An unreadable record names no rows. */ }
  return { field: GROUPING_ROWS.standard.field, rows: raw ?? "" };
}

/** Observe Analyze changes while Task QA remains mounted in another tab. */
function subscribe(listener: () => void) {
  window.addEventListener("storage", listener);
  window.addEventListener("ge-task-qa-analyze", listener);
  return () => {
    window.removeEventListener("storage", listener);
    window.removeEventListener("ge-task-qa-analyze", listener);
  };
}

/** Browser preferences are available only after hydration. */
function serverSnapshot() { return null; }

const pending = new Map<string, number>();

type Preference = "standard" | "models";
/** What only the browser keeps with a handoff; `opened` marks a group Analyze opened with none chosen. */
type BrowserSelection = { opened?: boolean; preference?: Preference; urlRows?: string[]; metricsPage?: string; metricsOffset?: number; metricsRead?: string };
type Selectors = Omit<QaAnalyzeSelection, "evidence_digest"> & BrowserSelection;

/** The pending selectors supersede the last confirmed handoff until another tab replaces it. */
function current(storageKey: string) {
  const saved = localStorage.getItem(storageKey);
  const draft = localStorage.getItem(draftKey(storageKey));
  try { return draft && JSON.parse(draft).previous === saved ? draft : saved ?? ""; }
  catch { return ""; }
}

/** Reserve the next handoff before leaving Metrics can cancel the evidence read. */
export function deferQaAnalyzeSelection(userId: string, benchmarkId: string, selection: Selectors, preference: Preference) {
  const storageKey = key(userId, benchmarkId);
  pending.set(storageKey, (pending.get(storageKey) ?? 0) + 1);
  try {
    const draft = JSON.stringify({...selection, preference, pending: crypto.randomUUID(), previous: localStorage.getItem(storageKey)});
    localStorage.setItem(draftKey(storageKey), draft);
    window.dispatchEvent(new Event("ge-task-qa-analyze"));
    return draft;
  } catch { return undefined; }
}

/** Publish selectors with a compact checksum of the exact graded attempts the user saw. */
export async function rememberQaAnalyzeSelection(userId: string, benchmarkId: string, selection: Selectors, trialIds: string[], preference?: Preference, expected?: string) {
  const storageKey = key(userId, benchmarkId);
  let before: string;
  try { before = current(storageKey); } catch { return; }
  if (expected !== undefined && before !== expected) return;
  const generation = (pending.get(storageKey) ?? 0) + 1;
  pending.set(storageKey, generation);
  const bytes = new TextEncoder().encode(JSON.stringify([...new Set(trialIds)].sort()));
  const digest = selection.candidate_ids.length ? await crypto.subtle.digest("SHA-256", bytes) : null;
  if (pending.get(storageKey) !== generation) return;
  // `preference` is the viewer's chosen grouping, which a Standard fallback does not match; the server never sees it.
  const value = digest ? JSON.stringify({ ...selection, evidence_digest: [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join(""), ...(preference ? { preference } : {}) }) : "";
  try {
    if (before === value || current(storageKey) !== before) return;
    localStorage.setItem(storageKey, value);
    localStorage.removeItem(draftKey(storageKey));
    window.dispatchEvent(new Event("ge-task-qa-analyze"));
  } catch { /* Task QA requires a resolved selection when browser preferences are disabled. */ }
}

/** Send the confirmed selection without the browser's grouping choice, opening mark, URL picks or page metadata. */
function selectionBody(saved: string) {
  const body = JSON.parse(saved) as QaAnalyzeSelection & BrowserSelection;
  delete body.preference;
  delete body.opened;
  delete body.urlRows;
  delete body.metricsPage;
  delete body.metricsOffset;
  delete body.metricsRead;
  return body;
}

/** Drop the saved handoff once a chat used it or the user discarded it; Analyze republishes on its next visit. */
export function forgetQaAnalyzeSelection(userId: string, benchmarkId: string) {
  const storageKey = key(userId, benchmarkId);
  pending.set(storageKey, (pending.get(storageKey) ?? 0) + 1);
  try {
    const field = rowField(current(storageKey));
    const rows = new URLSearchParams(window.location.search).getAll(field).filter(Boolean);
    localStorage.setItem(usedKey(storageKey), JSON.stringify({ field, rows }));
    localStorage.removeItem(storageKey);
    localStorage.removeItem(draftKey(storageKey));
    window.dispatchEvent(new Event("ge-task-qa-analyze"));
  } catch { /* Without browser storage there is no saved handoff to drop. */ }
}

/** Take every graded attempt from a matching complete page, or leave the whole selection unresolved. */
function selectedTrials(page: BenchmarkLeaderboardPage | ModelGroupPage | undefined, selection: Selectors, asked: string | null) {
  const models = selection.grouping === "models";
  // Review finding (another group's page that names none passes as the asked group's) shown invalid: the read is keyed by *asked* and keeps no earlier answer.
  if (!page || page.building || page.offset !== (selection.metricsOffset ?? 0)
    || pageGroupId(page, asked) !== selection.group_id || (page.partition_id ?? null) !== selection.partition_id
    || page.revision !== selection.revision) return;
  // A Model groups page repeats its unfinished groups in `incomplete`; one not run yet stays selected and adds no attempts.
  const rows = models ? (page as ModelGroupPage).items.filter(row => selection.candidate_ids.includes(GROUPING_ROWS.models.rowId(row.model_group_id)))
    : [...page.items, ...page.incomplete].filter(row => selection.candidate_ids.includes(GROUPING_ROWS.standard.rowId(row.configuration_id)));
  return trialsForRows(rows, selection.candidate_ids, models);
}

/** Refuse a partial handoff. A saved Model group can be selected before its first run. */
export function trialsForRows(rows: BenchmarkLeaderboardRow[], ids: readonly string[], models = false) {
  if (rows.length !== ids.length || rows.some(row => (!models && !row.evidence.length)
    || (row.evidence_count !== undefined && row.evidence_count !== row.evidence.length))) return;
  return rows.flatMap(row => row.evidence.map(trial => trial.trial_id));
}

/** Resolve the saved Analyze selectors through the server's canonical leaderboard reader. */
export function useQaAnalyzeSelection(userId: string, benchmarkId?: string, open = true, activeModels?: boolean) {
  const enabled = useContext(ViewShown) && open;
  const navigation = useLeaderboardGroupSelection(userId, benchmarkId ?? "", enabled && Boolean(benchmarkId));
  const read = useCallback(() => {
    try { return benchmarkId ? current(key(userId, benchmarkId)) : ""; } catch { return ""; }
  }, [userId, benchmarkId]);
  const saved = useSyncExternalStore(subscribe, read, serverSnapshot);
  const readUsed = useCallback(() => {
    try { return benchmarkId ? localStorage.getItem(usedKey(key(userId, benchmarkId))) ?? "" : ""; } catch { return ""; }
  }, [userId, benchmarkId]);
  const used = useSyncExternalStore(subscribe, readUsed, serverSnapshot);
  const selection = useMemo(/** Read selectors separately from their evidence and browser metadata. */ () => {
    try {
      const parsed = saved ? JSON.parse(saved) : undefined;
      if (Array.isArray(parsed?.candidate_ids)) return parsed as Selectors & {pending?: string};
    } catch { /* The preview query reports invalid browser preferences. */ }
  }, [saved]);
  const draft = !!selection?.pending;
  // Model groups has one setup per benchmark, so it resolves no Standard group or partition.
  const models = selection?.grouping === "models";
  const consumed = usedRows(used);
  // With no handoff saved, read the field the used one came from, not the other grouping's rows Analyze kept.
  const field = saved ? GROUPING_ROWS[models ? "models" : "standard"].field : consumed.field;
  const catalog = useQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(userId, benchmarkId ?? ""), "groups-summary"],
    enabled: enabled && Boolean(benchmarkId && selection && !models && !navigation.groupId),
    queryFn: ({ signal }) => fetchLeaderboardGroupsSummary(benchmarkId!, signal),
    refetchOnWindowFocus: false,
  });
  const resolvingGroup = Boolean(selection && !models && !navigation.groupId && (catalog.isPending || catalog.isFetching));
  // With no group chosen, a handoff's own group stands while it is listed if Analyze opened it, else the first does.
  const openedGroup = selection?.opened ? catalog.data?.groups.find((group) => group.group_id === selection.group_id) : undefined;
  const effectiveGroupId = navigation.groupId ?? (openedGroup ?? catalog.data?.groups[0])?.group_id;
  const needsPage = Boolean(selection && (models ? draft : effectiveGroupId && (draft || !navigation.partitionId)));
  const offset = selection?.metricsOffset ?? 0;
  // Give each draft its own read, then keep that read when confirmation still needs the default partition.
  const metricsRead = selection?.pending ?? selection?.metricsRead;
  const page = useQuery({
    queryKey: models ? [...modelGroupScopes.page(modelGroupKey("custom", userId, benchmarkId ?? "", "custom")), {metricsRead}]
      : [...customBenchmarkKeys.leaderboard(userId, benchmarkId ?? ""), effectiveGroupId, navigation.partitionId, null, offset,
      ...(selection?.metricsPage ? [{evidencePage: selection.metricsPage}] : []), ...(metricsRead ? [{metricsRead}] : [])],
    // The same revision can gain attempts. A pending selection needs a current answer before publishing its checksum.
    ...(draft ? {staleTime: 0} : {}),
    enabled: enabled && Boolean(benchmarkId && needsPage) && !resolvingGroup,
    queryFn: /** Resolve the current partition and any rows left pending by Metrics. */ ({ signal }): Promise<BenchmarkLeaderboardPage | ModelGroupPage> => models
      ? fetchEveryModelGroup("custom", benchmarkId!, "custom", signal) : fetchBenchmarkLeaderboard(benchmarkId!, { groupId: effectiveGroupId, partitionId: navigation.partitionId, revision: null, offset, signal }),
    // Model groups keeps the client's one retry, for a page replaced between two of its reads.
    ...(models ? {} : {retry: false}),
    refetchOnWindowFocus: false,
  });
  const resolvingDefault = resolvingGroup || Boolean(needsPage && (page.isPending || page.isFetching));
  const resolutionError = (!models && !navigation.groupId && catalog.error) || (needsPage && page.error);
  const effectivePartitionId = navigation.partitionId ?? page.data?.partition_id ?? null;
  const params = new URLSearchParams(saved === null || typeof window === "undefined" ? "" : window.location.search);
  const listed = params.getAll(field).filter(Boolean);
  // Analyze keeps its rows in the URL, so only a newly saved handoff revives used ones.
  const requested = !saved && consumed.rows === rowsKey(listed) ? [] : listed;
  const changed = params.has(field) && rowsKey(requested) !== rowsKey(selection?.urlRows ?? selection?.candidate_ids ?? []);
  const mismatch = !models && selection && !resolvingDefault && (selection.group_id !== effectiveGroupId || selection.partition_id !== effectivePartitionId);
  // A handoff is stale once the chosen grouping moved since it was saved and its rows no longer fit it.
  const chosen = selection && "preference" in selection ? selection.preference === "models" : models;
  const regrouped = Boolean(selection) && activeModels !== undefined && models !== activeModels && chosen !== activeModels;
  const trials = useMemo(() => selection?.pending && !resolvingDefault ? selectedTrials(page.data, selection, models ? null : effectiveGroupId ?? null) : undefined,
    [selection, resolvingDefault, page.data, models, effectiveGroupId]);
  const unavailable = changed || mismatch || regrouped || (draft && !resolvingDefault && !trials);
  useEffect(/** Finish the reserved handoff if Analyze unmounted before its checked page arrived. */ () => {
    if (!enabled || !benchmarkId || !selection || !saved || !trials || unavailable || resolutionError) return;
    const {grouping, group_id, partition_id, revision, candidate_ids, analysis_ids, urlRows, opened, metricsPage, metricsOffset} = selection;
    void rememberQaAnalyzeSelection(userId, benchmarkId, {grouping, group_id, partition_id, revision, candidate_ids, analysis_ids, urlRows, opened, metricsPage, metricsOffset, metricsRead},
      trials, selection.preference, saved);
  }, [enabled, benchmarkId, selection, saved, trials, unavailable, resolutionError, userId, metricsRead]);
  const query = useQuery({
    queryKey: ["task-qa-analyze-context", userId, benchmarkId, saved],
    enabled: enabled && Boolean(benchmarkId && saved) && !draft && !unavailable && !resolvingDefault && !resolutionError,
    queryFn: ({ signal }) => qaRequest<QaContext>(`/benchmarks/${benchmarkId}/analyze-context`, "POST", selectionBody(saved!), signal),
    retry: false,
    refetchOnWindowFocus: false,
  });
  return { ...query, selected: Boolean(saved || requested.length),
    data: draft || unavailable || resolvingDefault || resolutionError ? undefined : query.data,
    isPending: !resolutionError && (resolvingDefault || (!unavailable && query.isPending)),
    refetch: !models && !navigation.groupId && (catalog.error || !effectiveGroupId) ? catalog.refetch : draft || (needsPage && page.error) ? page.refetch : query.refetch,
    error: resolutionError || (unavailable ? new Error((regrouped ? activeModels : models) ? "Open Analyze to resolve the selected model groups." : "Open Analyze to resolve the selected rows for the active leaderboard group.") : query.error) };
}

export type QaAnalyzeHandoff = ReturnType<typeof useQaAnalyzeSelection>;
