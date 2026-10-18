"use client";

import { useEffect, useRef } from "react";
import type { TranscriptReadState } from "@/lib/transcript-read";

/** Keep trajectory loading and failures local, and request more only near the loaded viewport. */
export function TranscriptReadStatus({ state }: { state?: TranscriptReadState }) {
  const sentinel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!state?.hasMore || state.error || state.isFetching || !sentinel.current || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) state.loadMore();
    }, { rootMargin: "300px 0px" });
    observer.observe(sentinel.current);
    return () => observer.disconnect();
  }, [state]);
  if (!state || (!state.isPending && !state.error && !state.hasMore)) return null;
  return (
    <div ref={sentinel} className="border-t border-border-soft p-3 text-xs text-muted" role={state.error ? "alert" : "status"}>
      {state.error ? <>{state.error.message} <button type="button" className="text-accent underline" onClick={state.retry}>Retry transcript</button></> : state.isPending ? "Loading transcript…" : <>
        {state.loadedSteps} of {state.totalSteps ?? "all"} recorded steps loaded. {state.isFetching ? "Loading more…" : <button type="button" className="text-accent underline" onClick={state.loadMore}>Load more steps</button>}
      </>}
    </div>
  );
}
