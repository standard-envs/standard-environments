"use client";

import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useIdentity } from "@/lib/identity";
import { ZERO_QUERY_TTL } from "@/lib/zero-connection";
import { useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";
import { preparedDisplayQuery } from "@/data/prepared-display";
import { trialDetailQuery } from "@/data/trial-detail-query";
import { taskPreviewQuery } from "@/data/task-preview-query";

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const TARGET = new RegExp(`^/(tasks|trials)/(${UUID})(?:/|$)`, "i");

/** Warm the same bounded reads on task and run link hover, focus or touch. */
export function ReadIntentPrefetch() {
  const client = useQueryClient();
  const { identity } = useIdentity();
  const zero = useZeroReadClient();
  useEffect(() => () => { client.removeQueries({ queryKey: ["prepared-display", identity.userId] }); }, [client, identity.userId]);
  useEffect(() => {
    const cleanups = new Map<string, () => void>();
    /** Limit intent prefetch to real same-origin resource links and metadata. */
    const prefetch = (event: Event) => {
      const anchor = event.target instanceof Element ? event.target.closest("a[href]") : null;
      if (!(anchor instanceof HTMLAnchorElement) || anchor.origin !== location.origin) return;
      const match = TARGET.exec(anchor.pathname);
      if (!match) return;
      const [, kind, id] = match;
      if (kind === "tasks") void client.prefetchQuery(taskPreviewQuery(id!, identity.userId));
      else {
        void client.prefetchQuery(trialDetailQuery(id!, identity.userId));
        void client.prefetchQuery(preparedDisplayQuery(id!, identity.userId));
      }
      if (zero && !cleanups.has(`${kind}:${id}`)) {
        const preload = kind === "tasks"
          ? zero.preload(zeroReadQueries.tasks.display({ taskId: id! }), { ttl: ZERO_QUERY_TTL })
          : zero.preload(zeroReadQueries.trials.display({ trialId: id!, artifactPath: "agent/trajectory.json" }), { ttl: ZERO_QUERY_TTL });
        cleanups.set(`${kind}:${id}`, preload.cleanup);
        void preload.complete.catch(() => preload.cleanup());
        if (cleanups.size > 32) {
          const oldest = cleanups.keys().next().value as string;
          cleanups.get(oldest)?.();
          cleanups.delete(oldest);
        }
      }
    };
    for (const type of ["pointerover", "focusin", "touchstart"]) document.addEventListener(type, prefetch, { passive: true });
    return () => {
      for (const type of ["pointerover", "focusin", "touchstart"]) document.removeEventListener(type, prefetch);
      for (const cleanup of cleanups.values()) cleanup();

    };
  }, [client, identity.userId, zero]);
  return null;
}
