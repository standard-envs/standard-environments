"use client";

import { useCallback, useMemo, useSyncExternalStore } from "react";
import { pushLeaderboardView } from "./leaderboard-group-selection";

const PARAM = "leaderboard_sort";
const EVENT = "ge-leaderboard-sort";
const PASS_AT_K = /^pass@[1-9][0-9]*$/;

/** The table's fixed sortable columns, in heading order, by the id the API sorts on. */
export const LEADERBOARD_SORT_COLUMNS = [
  { id: "rank", label: "Rank" }, { id: "model", label: "Model" }, { id: "harness", label: "Harness / version" },
  { id: "reasoning", label: "Reasoning" }, { id: "mean_score", label: "Mean score" }, { id: "rounds", label: "Rounds" },
  { id: "tasks", label: "Tasks" }, { id: "tokens", label: "Tokens / round" },
  { id: "completion", label: "Completion time / round" }, { id: "cost", label: "Cost / round" },
] as const;
const FIXED = new Set<string>(LEADERBOARD_SORT_COLUMNS.map(/** Collect each fixed id. */ (column) => column.id));

/** Read `column:asc|desc` items in priority order, dropping unknown, malformed and repeated columns. */
export function parseLeaderboardSort(text: string | null): string[] {
  const seen = new Set<string>();
  return (text ?? "").split(",").filter(/** Keep the first known item per column. */ (item) => {
    const [column, direction, ...rest] = item.split(":");
    if (rest.length || (direction !== "asc" && direction !== "desc") || seen.has(column)) return false;
    if (!FIXED.has(column) && !PASS_AT_K.test(column)) return false;
    seen.add(column);
    return true;
  });
}

/** One header click: an unsorted column joins last descending, descending turns ascending, ascending leaves. */
export function nextLeaderboardSort(sort: readonly string[], column: string): string[] {
  const current = sort.find(/** Find this column's item. */ (item) => item.startsWith(`${column}:`));
  if (!current) return [...sort, `${column}:desc`];
  if (current.endsWith(":desc")) return sort.map(/** Flip only this column, keeping its priority. */ (item) => item === current ? `${column}:asc` : item);
  return sort.filter(/** Drop this column; later keys move up. */ (item) => item !== current);
}

/** Follow history traversal and this tab's own sort changes. */
function subscribe(listener: () => void) {
  window.addEventListener("popstate", listener);
  window.addEventListener(EVENT, listener);
  return /** Detach both listeners. */ () => {
    window.removeEventListener("popstate", listener);
    window.removeEventListener(EVENT, listener);
  };
}

/** The sort as the URL holds it. */
function read(param = PARAM) { return new URLSearchParams(window.location.search).get(param) ?? ""; }

/** Render unsorted until hydration reads the URL. */
function serverSnapshot() { return ""; }

/** The leaderboard's sort, kept in the URL so reloads, history and shared links keep it. */
export function useLeaderboardSort(param = PARAM) {
  const snapshot = useCallback(/** Read only this mode's URL order. */ () => read(param), [param]);
  const text = useSyncExternalStore(subscribe, snapshot, serverSnapshot);
  const sort = useMemo(/** Parse once per URL value. */ () => parseLeaderboardSort(text), [text]);
  const setSort = useCallback(/** Push the new order as a history entry. */ (next: readonly string[]) => {
    const url = new URL(window.location.href);
    if (next.length) url.searchParams.set(param, next.join(",")); else url.searchParams.delete(param);
    pushLeaderboardView(url);
    window.dispatchEvent(new Event(EVENT));
  }, [param]);
  return { sort, setSort };
}
