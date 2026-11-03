"use client";

import { useCallback, useSyncExternalStore } from "react";

import { type GroupOwnerKind } from "@/data/leaderboard-group-owners";

const EVENT = "ge-leaderboard-grouping";

export type LeaderboardGroupingMode = "standard" | "models";

/** Per grouping, the URL field Analyze keeps its ticked rows in and the id one row carries there;
 *  `choiceId` is the id of the Task QA picker's Model groups evidence group. */
export const GROUPING_ROWS = {
  standard: { field: "compare", rowId: (configurationId: string) => `row:${configurationId}` },
  models: { field: "model_lineup", rowId: (modelGroupId: string) => `group:${modelGroupId}`, choiceId: "models" },
} as const satisfies Record<LeaderboardGroupingMode, { field: string; rowId: (id: string) => string; choiceId?: string }>;

/** One viewer's remembered grouping for one benchmark or dataset card, in this browser. */
function leaderboardGroupingKey(userId: string, ownerKind: GroupOwnerKind, ownerId: string) {
  return `ge.leaderboard-grouping:${userId}:${ownerKind}:${ownerId}`;
}

/** This tab's choices when browser storage refuses writes, so a click still switches. */
const unstored = new Map<string, LeaderboardGroupingMode>();

/** Narrow a stored value to a grouping, or null when there is none. */
function mode(value: string | null | undefined): LeaderboardGroupingMode | null {
  return value === "models" || value === "standard" ? value : null;
}

/** Server markup waits for the client's stored choice and saved setup. */
function serverSnapshot(): LeaderboardGroupingMode | null { return null; }

/** The viewer's last grouping choice for this owner, kept in browser storage and never in
 * the URL, so a return or reload reopens it; null lets the saved setup decide. */
export function useLeaderboardGrouping(userId: string, ownerKind: GroupOwnerKind, ownerId: string) {
  const key = leaderboardGroupingKey(userId, ownerKind, ownerId);
  const subscribe = useCallback(/** Follow this key's choices from this tab and others. */ (listener: () => void) => {
    /** Re-read on this key's change; another tab's write supersedes an unstored choice. */
    const changed = (event: Event) => {
      if (event instanceof StorageEvent && event.key !== key) return;
      if (event instanceof StorageEvent) unstored.delete(key);
      listener();
    };
    window.addEventListener("storage", changed); window.addEventListener(EVENT, changed);
    return /** Remove the choice observers. */ () => { window.removeEventListener("storage", changed); window.removeEventListener(EVENT, changed); };
  }, [key]);
  // Review (`?leaderboard_grouping=` no longer selects the view, PR 1404): by decision. The
  // principal's Q3 answer keeps the choice per viewer, not in the URL, since a link's
  // `standard` sticking across tabs was the bug; an old link opens the remembered view.
  const read = useCallback(/** Read this tab's unstored choice, then browser storage. */ () => {
    try { return unstored.get(key) ?? mode(localStorage.getItem(key)); } catch { return unstored.get(key) ?? null; }
  }, [key]);
  const grouping = useSyncExternalStore(subscribe, read, serverSnapshot);
  const chooseGrouping = useCallback(/** Remember the choice, so it wins over the saved setup's opening view. */ (value: LeaderboardGroupingMode) => {
    try { localStorage.setItem(key, value); unstored.delete(key); } catch { unstored.set(key, value); }
    window.dispatchEvent(new Event(EVENT));
  }, [key]);
  return { grouping, chooseGrouping };
}
