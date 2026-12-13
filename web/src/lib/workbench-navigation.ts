"use client";

import { hashKey, useQueryClient, type QueryKey, type QueryObserverResult, type RefetchOptions } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";

import { afterCurrentQueryReads } from "@/lib/live-events";
import { useZeroListChange } from "@/lib/zero-reads";

type Refetch<T> = (options?: RefetchOptions) => Promise<QueryObserverResult<T>>;

/** Open a protected task only from a read begun at activation in the current scope. */
export function useWorkbenchNavigation<T>(queryKey: QueryKey, refetch: Refetch<T>, enabled: boolean) {
  const client = useQueryClient();
  const router = useRouter();
  const generation = useZeroListChange();
  const scope = hashKey([queryKey, generation]);
  const activation = useMemo(() => ({ scope, enabled, running: false }), [scope, enabled]);
  const active = useRef<typeof activation | null>(null);
  const [notice, setNotice] = useState<{ activation: typeof activation; text: string } | null>(null);
  useLayoutEffect(() => {
    active.current = activation.enabled ? activation : null;
    return () => { active.current = null; };
  }, [activation]);

  const open = useCallback(async (destination: (data: T) => string | null) => {
    const request = active.current;
    if (request !== activation || request.running) return;
    request.running = true;
    setNotice(null);
    try {
      await afterCurrentQueryReads(client, { queryKey, exact: true }, async () => {
        if (active.current !== request) return;
        const { data } = await refetch({ cancelRefetch: false, throwOnError: true });
        if (active.current !== request) return;
        const href = data === undefined ? null : destination(data);
        if (href) router.push(href);
        else setNotice({ activation: request, text: "This task is unavailable." });
      });
    } catch (error) {
      if (active.current === request) {
        setNotice({ activation: request, text: error instanceof Error ? error.message : "Could not check task access." });
      }
    } finally {
      request.running = false;
    }
  }, [activation, client, queryKey, refetch, router]);

  return { open, notice: notice?.activation === activation ? notice.text : null };
}
