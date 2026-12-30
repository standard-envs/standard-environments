"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useSyncExternalStore } from "react";

const SAVE_COMPARISON = "ge-save-leaderboard-comparison";

/** Save a comparison that the URL leaves implicit on the current history entry. */
function rememberComparison(key: string, groupId: string | null, partitionId: string | null) {
  const url = new URL(window.location.href);
  if (url.searchParams.has("leaderboard_group")) return;
  const state = window.history.state;
  window.history.replaceState({ ...state, geLeaderboardSelection: { ...state?.geLeaderboardSelection, [key]: [groupId, partitionId] } }, "", url);
}

/** Carry the current implicit comparison when a leaderboard display control adds history. */
export function pushLeaderboardView(url: URL) {
  window.dispatchEvent(new Event(SAVE_COMPARISON));
  window.history.pushState(window.history.state, "", url);
}

/** Scope active comparison navigation to the signed-in user and benchmark. */
function storageKey(userId: string, benchmarkId: string) { return `ge.leaderboard-group:${userId}:${benchmarkId}`; }

/** Defer browser navigation until hydration. */
function serverSnapshot() { return null; }

/** Preserve explicit shared links before falling back to this user's benchmark preference. */
export function useLeaderboardGroupSelection(userId: string, benchmarkId: string, enabled = true) {
  const key = storageKey(userId, benchmarkId);
  const restoringHistory = useRef(false);
  /** Observe history traversal separately from shared preference changes. */
  const subscribe = useCallback((listener: () => void) => {
    /** Restore entry-specific choices only for an actual history traversal. */
    const restore = () => { restoringHistory.current = true; listener(); };
    /** Let subsequent shared choices supersede a restored implicit entry. */
    const shared = (event: Event) => {
      if (event instanceof StorageEvent && event.key !== key) return;
      if (event instanceof CustomEvent && event.detail?.key !== key) return;
      restoringHistory.current = false; listener();
    };
    window.addEventListener("storage", shared);
    window.addEventListener("popstate", restore);
    window.addEventListener("ge-leaderboard-group", shared);
    return () => {
      window.removeEventListener("storage", shared);
      window.removeEventListener("popstate", restore);
      window.removeEventListener("ge-leaderboard-group", shared);
    };
  }, [key]);
  /** Read the explicit URL, traversed history state, then local preference in precedence order. */
  const read = useCallback(() => {
    if (!enabled) return "";
    const params = new URLSearchParams(window.location.search);
    if (params.has("leaderboard_group")) return JSON.stringify([params.get("leaderboard_group"), params.get("leaderboard_partition")]);
    const restored = window.history.state?.geLeaderboardSelection?.[key];
    if (restoringHistory.current && Array.isArray(restored)) return JSON.stringify(restored);
    try { return localStorage.getItem(key) ?? ""; } catch { return ""; }
  }, [key, enabled]);
  const saved = useSyncExternalStore(subscribe, read, serverSnapshot);
  let groupId: string | null = null;
  let partitionId: string | null = null;
  try {
    const values: unknown = JSON.parse(saved ?? "");
    if (Array.isArray(values) && typeof values[0] === "string") {
      groupId = values[0];
      partitionId = typeof values[1] === "string" ? values[1] : null;
    }
  } catch { /* An absent or invalid preference uses the canonical catalog default. */ }
  useEffect(() => {
    if (!enabled || !saved || restoringHistory.current) return;
    try { localStorage.setItem(key, saved); } catch { /* Shared URLs work without browser storage. */ }
  }, [key, saved, enabled]);
  useLayoutEffect(/** Save what this mounted comparison shows before the view pushes history. */ () => {
    if (!enabled) return;
    /** Record this benchmark's implicit comparison. */
    const remember = () => rememberComparison(key, groupId, partitionId);
    window.addEventListener(SAVE_COMPARISON, remember);
    return /** Stop saving for this comparison after its screen changes. */ () => window.removeEventListener(SAVE_COMPARISON, remember);
  }, [enabled, key, groupId, partitionId]);
  /** Save one active comparison without modifying its definition or any chat evidence. */
  function chooseComparison(id: string | null, partition: string | null = null) {
    const url = new URL(window.location.href);
    rememberComparison(key, groupId, partitionId);
    if (id) url.searchParams.set("leaderboard_group", id); else url.searchParams.delete("leaderboard_group");
    if (partition) url.searchParams.set("leaderboard_partition", partition); else url.searchParams.delete("leaderboard_partition");
    try { localStorage.setItem(key, id ? JSON.stringify([id, partition]) : ""); } catch { /* The URL remains the active selection. */ }
    window.history.pushState(id ? null : { geLeaderboardSelection: { [key]: [null, null] } }, "", url);
    window.dispatchEvent(new CustomEvent("ge-leaderboard-group", { detail: { key } }));
  }
  return { groupId, partitionId, chooseComparison, hydrated: saved !== null };
}
