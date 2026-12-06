"use client";

import { useCallback, useMemo, useSyncExternalStore } from "react";

const EVENT = "ge-leaderboard-columns";

/** One viewer's hidden leaderboard columns, in this browser. */
function columnsKey(userId: string) {
  return `ge.leaderboard-columns:${userId}`;
}

/** This tab's choice when browser storage refuses writes, so a tick still hides the column. */
const unstored = new Map<string, string>();

/** The hidden column ids a stored list names; a value that is not a list of names hides nothing. */
export function parseHiddenColumns(value: string | null | undefined): string[] {
  try {
    const parsed: unknown = JSON.parse(value ?? "[]");
    return Array.isArray(parsed) ? parsed.filter(/** Keep the entries that are names. */ (name): name is string => typeof name === "string") : [];
  } catch {
    return [];
  }
}

/** *hidden* with *id* added when absent and taken out when present. */
export function toggleColumn(hidden: readonly string[], id: string): string[] {
  return hidden.includes(id) ? hidden.filter(/** Drop the toggled id. */ (name) => name !== id) : [...hidden, id];
}

/** Server markup shows every column; the client's stored choice follows. */
function serverSnapshot(): string | null {
  return null;
}

/** The columns this viewer hid on the leaderboard, kept in browser storage and shared across tabs;
 *  every column shows until the viewer hides it. */
export function useHiddenColumns(userId: string) {
  const key = columnsKey(userId);
  const subscribe = useCallback(/** Follow this key's choices from this tab and others. */ (listener: () => void) => {
    /** Re-read on this key's change or a storage clear (a null key); another tab's write supersedes an unstored choice. */
    const changed = (event: Event) => {
      if (event instanceof StorageEvent && event.key !== null && event.key !== key) return;
      if (event instanceof StorageEvent) unstored.delete(key);
      listener();
    };
    window.addEventListener("storage", changed);
    window.addEventListener(EVENT, changed);
    return /** Remove the choice observers. */ () => {
      window.removeEventListener("storage", changed);
      window.removeEventListener(EVENT, changed);
    };
  }, [key]);
  const read = useCallback(/** Read this tab's unstored choice, then browser storage. */ () => {
    try {
      return unstored.get(key) ?? localStorage.getItem(key);
    } catch {
      return unstored.get(key) ?? null;
    }
  }, [key]);
  const stored = useSyncExternalStore(subscribe, read, serverSnapshot);
  const hidden = useMemo(/** Parse the stored list once per change. */ () => parseHiddenColumns(stored), [stored]);
  const toggle = useCallback(/** Flip one column and tell this tab's readers. */ (id: string) => {
    const next = JSON.stringify(toggleColumn(parseHiddenColumns(read()), id));
    try {
      localStorage.setItem(key, next);
      unstored.delete(key);
    } catch {
      unstored.set(key, next);
    }
    window.dispatchEvent(new Event(EVENT));
  }, [key, read]);
  return { hidden, toggle };
}
