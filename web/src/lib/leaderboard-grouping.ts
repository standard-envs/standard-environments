"use client";

import { useCallback, useSyncExternalStore } from "react";

const EVENT = "ge-leaderboard-grouping";

/** Observe explicit grouping navigation and browser history without a stored default. */
function subscribe(listener: () => void) {
  window.addEventListener("popstate", listener); window.addEventListener(EVENT, listener);
  return /** Remove navigation observers. */ () => { window.removeEventListener("popstate", listener); window.removeEventListener(EVENT, listener); };
}

// Review (PR 1343, per-card grouping): this is page-wide URL state, like `leaderboard_sort`.
// Two expanded dataset cards switch together and each shows correct data; a shared link
// keeps the one `leaderboard_grouping=models` parameter the feature documents.
/** Only the explicit shared URL selects model grouping. */
function read() { return new URLSearchParams(window.location.search).get("leaderboard_grouping") === "models"; }

/** Server markup always starts with Standard. */
function serverSnapshot() { return false; }

/** Keep grouping in the URL while preserving Standard sort and comparison parameters. */
export function useLeaderboardGrouping() {
  const models = useSyncExternalStore(subscribe, read, serverSnapshot);
  const chooseModels = useCallback(/** Change the grouping without touching either mode's selections. */ (enabled: boolean) => {
    const url = new URL(window.location.href);
    if (enabled) url.searchParams.set("leaderboard_grouping", "models"); else url.searchParams.delete("leaderboard_grouping");
    window.history.pushState(window.history.state, "", url); window.dispatchEvent(new Event(EVENT));
  }, []);
  return { models, chooseModels };
}
