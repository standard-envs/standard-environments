"use client";

import { useQuery } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";
import { qaRequest, type QaAnalyzeSelection, type QaContext } from "./task-qa-client";
import { customBenchmarkKeys } from "./custom-benchmarks-hooks";
import { fetchBenchmarkLeaderboard, fetchLeaderboardGroupsSummary } from "./custom-benchmark-leaderboard";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";

/** Keep selections private to the signed-in user and benchmark. */
function key(userId: string, benchmarkId: string) { return `ge.task-qa-analyze:${userId}:${benchmarkId}`; }

/** The rows a used handoff left in the URL, recorded so they read as no new request. */
function usedKey(storageKey: string) { return `${storageKey}:used`; }

/** The URL field each grouping keeps its ticked rows in. */
const ROW_FIELD = { standard: "compare", models: "model_lineup" } as const;

/** The field a saved handoff's rows live in, from the JSON the handoff was saved as. */
function rowField(saved: string | null | undefined) {
  try { return ROW_FIELD[JSON.parse(saved ?? "null")?.grouping === "models" ? "models" : "standard"]; } catch { return ROW_FIELD.standard; }
}

/** Compare two row lists by their rows, whatever order the URL holds them in. */
function rowsKey(rows: string[]) { return JSON.stringify([...rows].sort()); }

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
export async function rememberQaAnalyzeSelection(userId: string, benchmarkId: string, selection: Omit<QaAnalyzeSelection, "evidence_digest">, trialIds: string[]) {
  const storageKey = key(userId, benchmarkId);
  const generation = (pending.get(storageKey) ?? 0) + 1;
  pending.set(storageKey, generation);
  const bytes = new TextEncoder().encode(JSON.stringify([...new Set(trialIds)].sort()));
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  if (pending.get(storageKey) !== generation) return;
  const value = selection.candidate_ids.length ? JSON.stringify({ ...selection, evidence_digest: [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("") }) : "";
  try {
    if (localStorage.getItem(storageKey) === value) return;
    localStorage.setItem(storageKey, value);
    window.dispatchEvent(new Event("ge-task-qa-analyze"));
  } catch { /* Task QA requires a resolved selection when browser preferences are disabled. */ }
}

/** Drop the saved handoff once a chat used it or the user discarded it; Analyze republishes on its next visit. */
export function forgetQaAnalyzeSelection(userId: string, benchmarkId: string) {
  const storageKey = key(userId, benchmarkId);
  pending.set(storageKey, (pending.get(storageKey) ?? 0) + 1);
  try {
    const field = rowField(localStorage.getItem(storageKey));
    localStorage.setItem(usedKey(storageKey), rowsKey(new URLSearchParams(window.location.search).getAll(field).filter(Boolean)));
    localStorage.removeItem(storageKey);
    window.dispatchEvent(new Event("ge-task-qa-analyze"));
  } catch { /* Without browser storage there is no saved handoff to drop. */ }
}

/** Resolve the saved Analyze selectors through the server's canonical leaderboard reader. */
export function useQaAnalyzeSelection(userId: string, benchmarkId?: string, enabled = true) {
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
  const field = ROW_FIELD[models ? "models" : "standard"];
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
  const requested = !saved && used === rowsKey(listed) ? [] : listed;
  const changed = params.has(field) && JSON.stringify([...requested].sort()) !== JSON.stringify([...(selection?.candidate_ids ?? [])].sort());
  const mismatch = !models && selection && !resolvingDefault && (selection.group_id !== effectiveGroupId || selection.partition_id !== effectivePartitionId);
  const unavailable = changed || mismatch;
  const query = useQuery({
    queryKey: ["task-qa-analyze-context", userId, benchmarkId, saved],
    enabled: enabled && Boolean(benchmarkId && saved) && !unavailable && !resolvingDefault && !resolutionError,
    queryFn: ({ signal }) => qaRequest<QaContext>(`/benchmarks/${benchmarkId}/analyze-context`, "POST", JSON.parse(saved!), signal),
    retry: false,
    refetchOnWindowFocus: false,
  });
  return { ...query, selected: Boolean(saved || requested.length),
    data: unavailable || resolvingDefault || resolutionError ? undefined : query.data,
    isPending: !resolutionError && (resolvingDefault || (!unavailable && query.isPending)),
    refetch: !models && !navigation.groupId && catalog.error ? catalog.refetch : !models && !navigation.partitionId && defaultPartition.error ? defaultPartition.refetch : query.refetch,
    error: resolutionError || (unavailable ? new Error("Open Analyze to resolve the selected rows for the active leaderboard group.") : query.error) };
}

export type QaAnalyzeHandoff = ReturnType<typeof useQaAnalyzeSelection>;
