"use client";

import { useQuery } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";
import { qaRequest, type QaAnalyzeSelection, type QaContext } from "./task-qa-client";
import { customBenchmarkKeys } from "./custom-benchmarks-hooks";
import { fetchLeaderboardGroupsSummary } from "./custom-benchmark-leaderboard";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";

/** Keep selections private to the signed-in user and benchmark. */
function key(userId: string, benchmarkId: string) { return `ge.task-qa-analyze:${userId}:${benchmarkId}`; }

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

/** Resolve the saved Analyze selectors through the server's canonical leaderboard reader. */
export function useQaAnalyzeSelection(userId: string, benchmarkId?: string, enabled = true) {
  const navigation = useLeaderboardGroupSelection(userId, benchmarkId ?? "", enabled && Boolean(benchmarkId));
  const read = useCallback(() => {
    try { return benchmarkId ? localStorage.getItem(key(userId, benchmarkId)) ?? "" : ""; } catch { return ""; }
  }, [userId, benchmarkId]);
  const saved = useSyncExternalStore(subscribe, read, serverSnapshot);
  let selection: QaAnalyzeSelection | undefined;
  try {
    const parsed = saved ? JSON.parse(saved) : undefined;
    if (Array.isArray(parsed?.candidate_ids)) selection = parsed;
  } catch { /* The preview query reports invalid browser preferences. */ }
  const catalog = useQuery({
    queryKey: [...customBenchmarkKeys.leaderboard(userId, benchmarkId ?? ""), "groups-summary"],
    enabled: enabled && Boolean(benchmarkId && selection && !navigation.groupId),
    queryFn: ({ signal }) => fetchLeaderboardGroupsSummary(benchmarkId!, signal),
    refetchOnWindowFocus: false,
  });
  const resolvingDefault = Boolean(selection && !navigation.groupId && (catalog.isPending || catalog.isFetching));
  const effectiveGroupId = navigation.groupId ?? catalog.data?.groups[0]?.group_id;
  const params = new URLSearchParams(saved === null || typeof window === "undefined" ? "" : window.location.search);
  const requested = params.getAll("compare").filter(Boolean).sort();
  const changed = params.has("compare") && JSON.stringify(requested) !== JSON.stringify([...(selection?.candidate_ids ?? [])].sort());
  const mismatch = selection && ((!resolvingDefault && selection.group_id !== effectiveGroupId) || (navigation.partitionId && selection.partition_id !== navigation.partitionId));
  const unavailable = changed || mismatch || (selection && params.has("baseline") && params.get("baseline") !== selection.baseline_id);
  const query = useQuery({
    queryKey: ["task-qa-analyze-context", userId, benchmarkId, saved],
    enabled: enabled && Boolean(benchmarkId && saved) && !unavailable && !resolvingDefault,
    queryFn: ({ signal }) => qaRequest<QaContext>(`/benchmarks/${benchmarkId}/analyze-context`, "POST", JSON.parse(saved!), signal),
    retry: false,
    refetchOnWindowFocus: false,
  });
  return { ...query, selected: Boolean(saved || requested.length),
    data: unavailable || resolvingDefault ? undefined : query.data,
    isPending: resolvingDefault || (!unavailable && query.isPending),
    refetch: !navigation.groupId && catalog.error ? catalog.refetch : query.refetch,
    error: (!navigation.groupId && catalog.error) || (unavailable ? new Error("Open Analyze to resolve the selected rows and baseline for the active leaderboard group.") : query.error) };
}

export type QaAnalyzeHandoff = ReturnType<typeof useQaAnalyzeSelection>;
