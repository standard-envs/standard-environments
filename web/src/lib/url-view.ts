"use client";

import { useSearchParams } from "next/navigation";
import { useState } from "react";

import { type BenchmarkView, viewFrom } from "./benchmark-views";

export type { BenchmarkView } from "./benchmark-views";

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

/** Mount from the current URL because history can restore older props, then follow changes to either input. */
// Review finding shown invalid (2026-11-11): Next commits each replaceState sync before a person's next
// click, and the props change only on a real navigation, which moves the URL to the same view.
function useFollowed<T>(fromProps: T, fromUrl: T) {
  const [value, setValue] = useState(fromUrl);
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
  const fromUrl = viewFrom(useSearchParams().get("view"), views);
  const [view, setView] = useFollowed(initialView, fromUrl);

  /** Switches tabs and mirrors the choice in the URL, before the view mounts and reads it. */
  function selectView(nextView: BenchmarkView) {
    replaceUrl(viewHref(window.location.pathname, window.location.search, nextView));
    setView(nextView);
  }

  return [view, selectView] as const;
}

/** A current query parameter, following later changes from the page or the URL. */
export function useUrlParam(name: string, initial: string | undefined): string | undefined {
  return useFollowed(initial, useSearchParams().get(name) ?? undefined)[0];
}
