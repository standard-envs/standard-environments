import { useLayoutEffect, useRef, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import type { useRankedBenchmarkSearch, useRankedTaskSearch } from "@/data/zero-ranked-search";
import { useIdentity } from "@/lib/identity";

type Paging = ReturnType<typeof useRankedBenchmarkSearch | typeof useRankedTaskSearch>;

/** Reserve the loaded grid's height and keep keyboard focus as the live window expands. */
export function RankedResults({ ranked, label, children }: {
  ranked: Paging; label: string; children: ReactNode;
}) {
  const { identity } = useIdentity();
  const area = useRef<HTMLDivElement>(null);
  const busy = ranked.isFetchingNextPage;
  useLayoutEffect(/** Release the reserved height when the loading indicator clears. */ () => {
    if (!busy && area.current) area.current.style.minHeight = "";
  });
  /** Measure before the expanded listener replaces the visible grid. */
  function loadMore() {
    if (busy || !area.current) return;
    area.current.style.minHeight = `${area.current.offsetHeight}px`;
    ranked.fetchNextPage();
  }
  return (
    <>
      <div ref={area} aria-busy={ranked.isPending || busy} className="flow-root space-y-4">
        {ranked.isPending ? <p className="mt-5 text-sm text-muted">Loading results…</p> : null}
        {!ranked.isPending && (!ranked.isUnavailable || ranked.items.length > 0) ? children : null}
      </div>
      {ranked.isUnavailable ? (
        <div role="alert" className="mt-5 flex items-center justify-between gap-2 rounded-md border border-warn bg-warn-dim px-3 py-2 text-xs text-warn">
          {identity.userId ? (
            <>
              Ranked search is unavailable. Check your live connection and try again.
              <button type="button" className="font-medium text-accent underline" onClick={ranked.refetch}>Retry</button>
            </>
          ) : "Sign in to use ranked search."}
        </div>
      ) : null}
      {!ranked.isUnavailable && (busy || (!ranked.isPending && ranked.hasNextPage)) ? (
        <div className="mt-5 flex justify-center">
          <Button type="button" aria-disabled={busy} onClick={loadMore}>
            {busy ? "Loading…" : label}
          </Button>
        </div>
      ) : null}
    </>
  );
}
