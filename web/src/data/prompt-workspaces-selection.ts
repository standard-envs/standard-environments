"use client";

import { useMemo, useSyncExternalStore } from "react";

const selectionEvent = "ge:prompt-selection";

/** The existing browser-local slot shared by Prompts and refinement defaults. */
const selectionSlot = (benchmarkId: string) => `ge.prompts.open.${benchmarkId}`;

/** Read the saved selection without conflating an absent preference with none selected. */
function selectionSnapshot(benchmarkId: string): string | null {
  try {
    return window.localStorage.getItem(selectionSlot(benchmarkId));
  } catch {
    return null;
  }
}

/** Discard malformed storage while preserving an explicitly empty selection. */
function parseSelection(stored: string | null): string[] | null {
  if (stored === null) return null;
  try {
    const paths: unknown = JSON.parse(stored);
    return Array.isArray(paths) ? paths.filter((path): path is string => typeof path === "string") : null;
  } catch {
    return null;
  }
}

/** The prompt files selected on the last visit to this benchmark. */
export function readPromptSelection(benchmarkId: string): string[] | null {
  return parseSelection(selectionSnapshot(benchmarkId));
}

/** Persist the selected files and notify other mounted surfaces in this window. */
export function writePromptSelection(benchmarkId: string, paths: readonly string[]): void {
  try {
    window.localStorage.setItem(selectionSlot(benchmarkId), JSON.stringify(paths));
    window.dispatchEvent(new Event(selectionEvent));
  } catch {
    // Storage off or full: the editors stay open for this visit only.
  }
}

/** Observe selections made in this window or another tab on the same origin. */
export function usePromptSelection(benchmarkId: string | undefined): string[] | null {
  const stored = useSyncExternalStore(
    /** Notify React when browser storage or the mounted Prompts workspace changes. */
    (notify) => {
      window.addEventListener("storage", notify);
      window.addEventListener(selectionEvent, notify);
      return () => {
        window.removeEventListener("storage", notify);
        window.removeEventListener(selectionEvent, notify);
      };
    },
    () => benchmarkId ? selectionSnapshot(benchmarkId) : null,
    () => null,
  );
  return useMemo(() => parseSelection(stored), [stored]);
}
