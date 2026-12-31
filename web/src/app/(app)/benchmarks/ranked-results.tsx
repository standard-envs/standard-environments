import { useLayoutEffect, useRef, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import type { BenchmarkHit, TaskHit } from "@/data/search-v2-client";
import type { RankedSearchHookResult } from "@/data/search-v2-hooks";
import type { RankedDisplay } from "@/data/search-v2-zero";

const withdrawals = new WeakMap<object, ReadonlySet<string>>();

/** Identify a publication or an exact task version in a ranked response. */
function hitKey(hit: TaskHit | BenchmarkHit) {
  return "task_id" in hit ? `${hit.task_id}:${hit.digest}` : hit.dataset_id;
}

/** Replace exclusions on a complete answer. Pending and unavailable reads leave them unchanged. */
function nextWithdrawals<Hit extends TaskHit | BenchmarkHit>(hits: readonly Hit[], display?: RankedDisplay<Hit>) {
  if (display?.status !== "withdrawn") return display?.status === "live" ? new Set<string>() : undefined;
  const visible = new Set(display.items.map(hitKey));
  return new Set(hits.map(hitKey).filter(/** Exclude missing versions. */ key => !visible.has(key)));
}

/** Keep the latest replica exclusions when falling back to cached HTTP pages. */
export function useRankedDisplay<Hit extends TaskHit | BenchmarkHit>(ranked: RankedSearchHookResult<Hit>, display?: RankedDisplay<Hit>) {
  const first = ranked.data?.pages[0];
  useLayoutEffect(/** Appends and remounts share the first page until HTTP replaces it. */ () => {
    const next = nextWithdrawals(ranked.items, display);
    if (first && next) withdrawals.set(first, next);
  }, [first, ranked.items, display]);
  if (!first || display?.status === "pending") return { items: undefined, total: undefined };
  const omitted = display?.status === "unavailable" && withdrawals.get(first);
  let items = display && display.status !== "unavailable" ? display.items : ranked.items;
  if (omitted && omitted.size) items = items.filter(/** Keep unanswered hits. */ hit => !omitted.has(hitKey(hit)));
  let total: number | undefined = ranked.total;
  if (items.length < ranked.items.length) total = ranked.hasNextPage ? undefined : items.length;
  return { items, total };
}

/** Reserve the loaded grid's height and keep keyboard focus while Zero checks a continuation. */
export function RankedResults({ ranked, pending, label, children }: {
  ranked: RankedSearchHookResult<unknown>; pending: boolean; label: string; children: ReactNode;
}) {
  const area = useRef<HTMLDivElement>(null);
  const continuing = pending && (ranked.data?.pages.length ?? 0) > 1;
  const busy = pending || ranked.isFetching;
  useLayoutEffect(/** Release the reserved space once paging and validation settle. */ () => {
    if (!continuing && !ranked.isFetchingNextPage && area.current) area.current.style.minHeight = "";
  }, [continuing, ranked.isFetchingNextPage, ranked.data?.pages, ranked.error]);
  /** Measure before the expanded listener replaces the visible grid. */
  function loadMore() {
    if (busy || !area.current) return;
    area.current.style.minHeight = `${area.current.offsetHeight}px`;
    void ranked.fetchNextPage();
  }
  return (
    <>
      <div ref={area} aria-busy={pending} className="flow-root space-y-4">{children}</div>
      {continuing || (!pending && ranked.hasNextPage) ? (
        <div className="mt-5 flex justify-center">
          <Button type="button" aria-disabled={busy} onClick={loadMore}>
            {continuing || ranked.isFetchingNextPage ? "Loading…" : label}
          </Button>
        </div>
      ) : null}
    </>
  );
}
