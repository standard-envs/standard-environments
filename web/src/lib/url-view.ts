"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";

/** A benchmark page's tab: its tasks, the runs over them, their scores, or its prompts. */
export type BenchmarkView = "tasks" | "runs" | "scores" | "prompts" | "analyze" | "qa" | "leaderboard";

/** Replace the URL now, keeping entry metadata but dropping Next's markers so it syncs its URL state. */
export function replaceUrl(url: string) {
  const state = { ...window.history.state };
  delete state.__NA;
  delete state._N;
  window.history.replaceState(state, "", url);
}

/** The page's tab, mirrored in `?view=`; a view arriving from the URL switches it in place.
 * Never key a page by its view: its own URL update returns as props and would remount it. */
export function useUrlView(initialView: BenchmarkView) {
  const router = useRouter();
  const [view, setView] = useState(initialView);
  const [seenView, setSeenView] = useState(initialView);
  if (seenView !== initialView) {
    setSeenView(initialView);
    setView(initialView);
  }

  /** Switches tabs and mirrors the choice in the URL; leaving Runs drops `view` and `group`. */
  function selectView(nextView: BenchmarkView) {
    const url = new URL(document.URL);
    if (nextView === "runs") url.searchParams.set("view", "runs");
    else if (nextView === "scores" || nextView === "prompts" || nextView === "analyze" || nextView === "qa" || nextView === "leaderboard") {
      url.searchParams.set("view", nextView);
      url.searchParams.delete("group");
    } else {
      url.searchParams.delete("view");
      url.searchParams.delete("group");
    }
    // A view mounting reads the URL before `router.replace` commits, so the URL changes first.
    replaceUrl(`${url.pathname}${url.search}`);
    setView(nextView);
    router.replace(`${url.pathname}${url.search}`, { scroll: false });
  }

  return [view, selectView] as const;
}
