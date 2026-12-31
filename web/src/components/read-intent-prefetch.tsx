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
    let hovered: Element | null = null;
    let lastTarget: EventTarget | null = null;
    /** Keep the same hover when crossing between children of a link. */
    const leave = (event: PointerEvent) => {
      lastTarget = null;
      if (!(event.relatedTarget instanceof Node) || !hovered?.contains(event.relatedTarget)) hovered = null;
    };
    /** Limit intent prefetch to real same-origin resource links and metadata. */
    const prefetch = (event: Event) => {
      const moving = event.type === "pointermove";
      if (moving) {
        if (event.target === lastTarget || ("pointerType" in event && event.pointerType === "touch")) return;
        lastTarget = event.target;
      }
      const anchor = event.target instanceof Element ? event.target.closest("a[href]") : null;
      if (moving) {
        if (anchor === hovered) return;
        hovered = anchor;
      }
      if (!(anchor instanceof HTMLAnchorElement) || anchor.origin !== location.origin || anchor.hasAttribute("data-no-read-prefetch")) return;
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
    // Scrolling can fire pointerover as rows pass beneath a stationary cursor.
    const events = ["pointermove", "focusin", "touchstart"];
    document.addEventListener("pointerout", leave);
    for (const type of events) document.addEventListener(type, prefetch, { passive: true });
    return () => {
      document.removeEventListener("pointerout", leave);
      for (const type of events) document.removeEventListener(type, prefetch);
      for (const cleanup of cleanups.values()) cleanup();

    };
  }, [client, identity.userId, zero]);
  return null;
}
