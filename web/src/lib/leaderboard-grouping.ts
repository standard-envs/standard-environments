"use client";

import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";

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
const unstored = new Map<string, string>();
const pendingChoices = new Set<string>();

/** Narrow a stored value to a grouping, or null when there is none. */
function mode(value: string | null | undefined): LeaderboardGroupingMode | null {
  return value === "models" || value === "standard" ? value : null;
}

/** Server markup waits for the client's stored choice and saved setup. */
function serverSnapshot(): string | null { return null; }

/** Read old choices and choices recorded with the setup they were made under. */
function parseChoice(value: string | null): { mode: LeaderboardGroupingMode; opening?: string | null; pending?: string } | null {
  const old = mode(value);
  if (old) return { mode: old };
  try {
    const choice = JSON.parse(value ?? "null");
    if (!mode(choice?.mode) || !(typeof choice.opening === "string" || choice.opening === null)) return null;
    return choice.opening === null && !pendingChoices.has(choice.pending) ? { mode: choice.mode } : choice;
  } catch { return null; }
}

/** The viewer's grouping choice and its opening setup, kept per owner in browser storage. */
export function useLeaderboardGrouping(userId: string, ownerKind: GroupOwnerKind, ownerId: string, identity: string | null | undefined) {
  const key = leaderboardGroupingKey(userId, ownerKind, ownerId);
  const pending = useRef<string | null>(null);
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
    try { return unstored.get(key) ?? localStorage.getItem(key); } catch { return unstored.get(key) ?? null; }
  }, [key]);
  useEffect(/** Scope an unresolved click to the view that made it. */ () => /** Drop its authority when the view closes. */ () => {
    if (!pending.current) return;
    pendingChoices.delete(pending.current);
    const stored = read();
    try {
      const choice = JSON.parse(stored ?? "null");
      if (choice?.pending !== pending.current) return;
      try { localStorage.setItem(key, choice.mode); unstored.delete(key); } catch { unstored.set(key, choice.mode); }
      window.dispatchEvent(new Event(EVENT));
    } catch { /* An invalid choice is already ignored. */ }
  }, [key, read]);
  const grouping = parseChoice(useSyncExternalStore(subscribe, read, serverSnapshot));
  const chooseGrouping = useCallback(/** Remember a scoped or pending choice, or an unscoped choice after a failed read. */ (value: LeaderboardGroupingMode, opening: string | null | undefined) => {
    if (pending.current) pendingChoices.delete(pending.current);
    pending.current = opening === null ? crypto.randomUUID() : null;
    if (pending.current) pendingChoices.add(pending.current);
    const stored = opening === undefined ? value : JSON.stringify({ mode: value, opening, ...(pending.current ? { pending: pending.current } : {}) });
    try { localStorage.setItem(key, stored); unstored.delete(key); } catch { unstored.set(key, stored); }
    window.dispatchEvent(new Event(EVENT));
  }, [key]);
  useEffect(/** Only the control that received the click may bind it to its opening read. */ () => {
    if (identity === undefined || !pending.current) return;
    const choice = parseChoice(read());
    if (choice?.opening === null && choice.pending === pending.current) chooseGrouping(choice.mode, identity ?? undefined);
  }, [identity, read, chooseGrouping]);
  return { grouping, chooseGrouping };
}
