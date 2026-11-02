"use client";

import { useCallback, useSyncExternalStore } from "react";

const EVENT = "ge-leaderboard-grouping";

export type LeaderboardGroupingMode = "standard" | "models";

/** Observe explicit grouping navigation and browser history without a stored default. */
function subscribe(listener: () => void) {
  window.addEventListener("popstate", listener); window.addEventListener(EVENT, listener);
  return /** Remove navigation observers. */ () => { window.removeEventListener("popstate", listener); window.removeEventListener(EVENT, listener); };
}

// Review (PR 1343, per-card grouping): this is page-wide URL state, like `leaderboard_sort`.
// Two expanded dataset cards switch together and each shows correct data; a shared link
// keeps the one `leaderboard_grouping` parameter the feature documents.
/** The grouping the URL names, or null when the saved setup decides the opening view. */
function read(): LeaderboardGroupingMode | null {
  const value = new URLSearchParams(window.location.search).get("leaderboard_grouping");
  return value === "models" || value === "standard" ? value : null;
}

/** Server markup waits for the client's URL and saved setup. */
function serverSnapshot(): LeaderboardGroupingMode | null { return null; }

/** Keep an explicit grouping choice in the URL while preserving Standard sort and comparison parameters. */
export function useLeaderboardGrouping() {
  const grouping = useSyncExternalStore(subscribe, read, serverSnapshot);
  const chooseGrouping = useCallback(/** Record the choice, so it wins over the saved setup's opening view. */ (value: LeaderboardGroupingMode) => {
    const url = new URL(window.location.href);
    url.searchParams.set("leaderboard_grouping", value);
    window.history.pushState(window.history.state, "", url); window.dispatchEvent(new Event(EVENT));
  }, []);
  return { grouping, chooseGrouping };
}
