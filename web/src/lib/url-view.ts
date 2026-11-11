"use client";

import { useSearchParams } from "next/navigation";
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

/** The path and query that show *view*: Runs keeps `group`, another view drops it, Tasks drops `view`. */
// Review finding shown invalid (2026-11-11): a switch always kept every other parameter, so a tab's
// link is the URL a reload of the switched page would read, `issue`, `analysis` and `compare` included.
export function viewHref(pathname: string, search: string, view: BenchmarkView): string {
  const params = new URLSearchParams(search);
  if (view === "tasks") params.delete("view");
  else params.set("view", view);
  if (view !== "runs") params.delete("group");
  const query = params.toString();
  return query ? `${pathname}?${query}` : pathname;
}

/** *fromProps* at first, then whichever of the page's props or its URL changed last. */
// Review finding shown invalid (2026-11-11): Next commits each replaceState sync before a person's next
// click, and the props change only on a real navigation, which moves the URL to the same view.
function useFollowed<T>(fromProps: T, fromUrl: T) {
  const [value, setValue] = useState(fromProps);
  const [seen, setSeen] = useState({ fromProps, fromUrl });
  if (seen.fromProps !== fromProps || seen.fromUrl !== fromUrl) {
    setSeen({ fromProps, fromUrl });
    setValue(seen.fromProps !== fromProps ? fromProps : fromUrl);
  }
  return [value, setValue] as const;
}

/** The page's tab, mirrored in `?view=`; a view arriving from the URL or the props switches it in place.
 * A switch only rewrites the URL, since a router navigation reloads the page when the server answers from another build. */
export function useUrlView(initialView: BenchmarkView, views: readonly BenchmarkView[]) {
  const raw = useSearchParams().get("view");
  const fromUrl = views.find((view) => view === raw) ?? "tasks";
  const [view, setView] = useFollowed(initialView, fromUrl);

  /** Switches tabs and mirrors the choice in the URL, before the view mounts and reads it. */
  function selectView(nextView: BenchmarkView) {
    replaceUrl(viewHref(window.location.pathname, window.location.search, nextView));
    setView(nextView);
  }

  return [view, selectView] as const;
}

/** A query parameter the server rendered, following later in-page writes of it. */
export function useUrlParam(name: string, initial: string | undefined): string | undefined {
  return useFollowed(initial, useSearchParams().get(name) ?? undefined)[0];
}
