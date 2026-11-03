"use client";

import { useQuery } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";
import { qaRequest, type QaAnalyzeSelection, type QaContext } from "./task-qa-client";
import { customBenchmarkKeys } from "./custom-benchmarks-hooks";
import { fetchBenchmarkLeaderboard, fetchLeaderboardGroupsSummary } from "./custom-benchmark-leaderboard";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";

/** Keep selections private to the signed-in user and benchmark. */
function key(userId: string, benchmarkId: string) { return `ge.task-qa-analyze:${userId}:${benchmarkId}`; }

/** The rows a used handoff left in the URL, recorded so they read as no new request. */
function usedKey(storageKey: string) { return `${storageKey}:used`; }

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

/** Publish selectors with a compact checksum of the exact graded attempts the user saw. */
export async function rememberQaAnalyzeSelection(userId: string, benchmarkId: string, selection: Omit<QaAnalyzeSelection, "evidence_digest">, trialIds: string[], preference?: "standard" | "models") {
  const storageKey = key(userId, benchmarkId);
  const generation = (pending.get(storageKey) ?? 0) + 1;
  pending.set(storageKey, generation);
  const bytes = new TextEncoder().encode(JSON.stringify([...new Set(trialIds)].sort()));
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  if (pending.get(storageKey) !== generation) return;
  // `preference` is the viewer's chosen grouping, which a Standard fallback does not match; the server never sees it.
  const value = selection.candidate_ids.length ? JSON.stringify({ ...selection, evidence_digest: [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join(""), ...(preference ? { preference } : {}) }) : "";
  try {
    if (localStorage.getItem(storageKey) === value) return;
    localStorage.setItem(storageKey, value);
    window.dispatchEvent(new Event("ge-task-qa-analyze"));
  } catch { /* Task QA requires a resolved selection when browser preferences are disabled. */ }
}

/** The saved handoff as the server reads it, without the browser-only `preference`. */
function selectionBody(saved: string) {
  const body = JSON.parse(saved) as QaAnalyzeSelection & { preference?: string };
  delete body.preference;
  return body;
}

/** Drop the saved handoff once a chat used it or the user discarded it; Analyze republishes on its next visit. */
export function forgetQaAnalyzeSelection(userId: string, benchmarkId: string) {
  const storageKey = key(userId, benchmarkId);
  pending.set(storageKey, (pending.get(storageKey) ?? 0) + 1);
  try {
    const field = rowField(localStorage.getItem(storageKey));
    const rows = new URLSearchParams(window.location.search).getAll(field).filter(Boolean);
    localStorage.setItem(usedKey(storageKey), JSON.stringify({ field, rows }));
    localStorage.removeItem(storageKey);
    window.dispatchEvent(new Event("ge-task-qa-analyze"));
  } catch { /* Without browser storage there is no saved handoff to drop. */ }
}

/** Resolve the saved Analyze selectors through the server's canonical leaderboard reader. */
export function useQaAnalyzeSelection(userId: string, benchmarkId?: string, enabled = true, activeModels?: boolean) {
  const navigation = useLeaderboardGroupSelection(userId, benchmarkId ?? "", enabled && Boolean(benchmarkId));
  const read = useCallback(() => {
    try { return benchmarkId ? localStorage.getItem(key(userId, benchmarkId)) ?? "" : ""; } catch { return ""; }
  }, [userId, benchmarkId]);
  const saved = useSyncExternalStore(subscribe, read, serverSnapshot);
  const readUsed = useCallback(() => {
    try { return benchmarkId ? localStorage.getItem(usedKey(key(userId, benchmarkId))) ?? "" : ""; } catch { return ""; }
  }, [userId, benchmarkId]);
  const used = useSyncExternalStore(subscribe, readUsed, serverSnapshot);
  let selection: QaAnalyzeSelection | undefined;
  try {
    const parsed = saved ? JSON.parse(saved) : undefined;
    if (Array.isArray(parsed?.candidate_ids)) selection = parsed;
  } catch { /* The preview query reports invalid browser preferences. */ }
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
  const effectiveGroupId = navigation.groupId ?? catalog.data?.groups[0]?.group_id;
  const defaultPartition = useQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(userId, benchmarkId ?? ""), effectiveGroupId, null, null, 0],
    enabled: enabled && Boolean(benchmarkId && selection && !models && effectiveGroupId && !navigation.partitionId) && !resolvingGroup,
    queryFn: /** Resolve the partition Analyze shows when no explicit partition is selected. */ ({ signal }) => fetchBenchmarkLeaderboard(benchmarkId!, { groupId: effectiveGroupId, partitionId: null, revision: null, offset: 0, signal }),
    retry: false,
    refetchOnWindowFocus: false,
  });
  const resolvingDefault = resolvingGroup || Boolean(selection && !models && !navigation.partitionId && (defaultPartition.isPending || defaultPartition.isFetching));
  const resolutionError = !models && ((!navigation.groupId && catalog.error) || (!navigation.partitionId && defaultPartition.error));
  const effectivePartitionId = navigation.partitionId ?? defaultPartition.data?.partition_id ?? null;
  const params = new URLSearchParams(saved === null || typeof window === "undefined" ? "" : window.location.search);
  const listed = params.getAll(field).filter(Boolean);
  // Analyze keeps its rows in the URL, so only a newly saved handoff revives used ones.
  const requested = !saved && consumed.rows === rowsKey(listed) ? [] : listed;
  const changed = params.has(field) && JSON.stringify([...requested].sort()) !== JSON.stringify([...(selection?.candidate_ids ?? [])].sort());
  const mismatch = !models && selection && !resolvingDefault && (selection.group_id !== effectiveGroupId || selection.partition_id !== effectivePartitionId);
  // A handoff is stale once the chosen grouping moved since it was saved and its rows no longer fit it.
  const chosen = selection && "preference" in selection ? selection.preference === "models" : models;
  const regrouped = Boolean(selection) && activeModels !== undefined && models !== activeModels && chosen !== activeModels;
  const unavailable = changed || mismatch || regrouped;
  const query = useQuery({
    queryKey: ["task-qa-analyze-context", userId, benchmarkId, saved],
    enabled: enabled && Boolean(benchmarkId && saved) && !unavailable && !resolvingDefault && !resolutionError,
    queryFn: ({ signal }) => qaRequest<QaContext>(`/benchmarks/${benchmarkId}/analyze-context`, "POST", selectionBody(saved!), signal),
    retry: false,
    refetchOnWindowFocus: false,
  });
  return { ...query, selected: Boolean(saved || requested.length),
    data: unavailable || resolvingDefault || resolutionError ? undefined : query.data,
    isPending: !resolutionError && (resolvingDefault || (!unavailable && query.isPending)),
    refetch: !models && !navigation.groupId && catalog.error ? catalog.refetch : !models && !navigation.partitionId && defaultPartition.error ? defaultPartition.refetch : query.refetch,
    error: resolutionError || (unavailable ? new Error((regrouped ? activeModels : models) ? "Open Analyze to resolve the selected model groups." : "Open Analyze to resolve the selected rows for the active leaderboard group.") : query.error) };
}

export type QaAnalyzeHandoff = ReturnType<typeof useQaAnalyzeSelection>;
