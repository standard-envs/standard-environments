import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo } from "react";
import { z } from "zod";

import type { Identity } from "@/contracts";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isQueryAccessRefused, useZeroRevocationReset } from "@/lib/zero-revocation-gate";
import { isZeroRevoked, useZeroRunGroupActivity } from "@/lib/zero-reads";

import { customBenchmarkKeys } from "./custom-benchmark-keys";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import type { BenchmarkSource } from "./run-groups-client";

const ownedIds = z.array(z.string().uuid());

/** The viewer's own run groups for the open SE Analyze rows, through Zero or one REST read. */
export function useAnalyzeRunOwnership(viewer: Identity, source: BenchmarkSource, runIds: ReadonlySet<string>) {
  const enabled = source.kind === "custom" && runIds.size > 0;
  const rows = useZeroRunGroupActivity(source.id, enabled);
  // A group whose submitter is unknown stays out, so a pooled run without one is asked of REST.
  const zeroOwners = useMemo(() => (Array.isArray(rows)
    ? new Map(rows.flatMap(({ groupId, submittedBy }) => (submittedBy === null ? [] : [[groupId, submittedBy] as const])))
    : undefined), [rows]);

  const client = useQueryClient();
  const queryKey = useMemo(() => [...customBenchmarkKeys.detail(viewer.userId, source.id), "analyze-owned-run-groups", viewer.role],
    [viewer.userId, source.id, viewer.role]);
  const resetting = useZeroRevocationReset(queryKey, enabled && isZeroRevoked(rows) ? rows.zeroReadRevokedAt : undefined);
  const refused = isQueryAccessRefused(client.getQueryCache().find({ queryKey, exact: true }));
  const complete = zeroOwners !== undefined && [...runIds].every((id) => zeroOwners.has(id));
  const viaRest = enabled && !resetting && (refused || (!complete && rows !== ZERO_PENDING));
  const rest = useQuery({
    queryKey,
    queryFn: /** Read only the caller's group IDs, scoped by the benchmark's current access. */ async ({ signal }) => {
      const payload = await fetchCustomBenchmarkJson(
        `/custom-benchmarks/${encodeURIComponent(source.id)}/analyze/owned-run-groups`, { signal },
      );
      return ownedIds.parse(payload);
    },
    enabled: viaRest,
    retry: false,
  });
  useLiveSubjects(viaRest ? [
    liveSubject.userRuns(viewer.userId),
    liveSubject.comparisonDefinition(source.id, viewer.userId),
  ] : [], queryKey);

  // Zero's full answer retires REST's: a run that later leaves the list must be asked again, not read from the cache.
  useEffect(() => { if (complete && !refused) void client.resetQueries({ queryKey, exact: true }); }, [client, complete, refused, queryKey]);

  const owned = useMemo(() => {
    if (!enabled || resetting || refused) return undefined;
    if (complete) return new Set([...zeroOwners].filter(([, owner]) => owner === viewer.userId).map(([id]) => id));
    return viaRest && rest.data ? new Set(rest.data) : undefined;
  }, [enabled, resetting, refused, complete, zeroOwners, viewer.userId, viaRest, rest.data]);

  return { owned, error: enabled && (viaRest || refused) ? rest.error : null, refresh: viaRest ? rest.refetch : undefined };
}
