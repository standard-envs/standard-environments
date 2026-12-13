import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo } from "react";
import { z } from "zod";

import type { Identity } from "@/contracts";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isQueryAccessRefused, useZeroRevocationReset } from "@/lib/zero-revocation-gate";
import { isZeroRevoked, useZeroRunGroupList } from "@/lib/zero-reads";

import { customBenchmarkKeys } from "./custom-benchmark-keys";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import { groupWireSchema, type BenchmarkSource } from "./run-groups-client";

const submitterFields = groupWireSchema.pick({ group_id: true, submitted_by: true });
const ownedIds = z.array(z.string().uuid());

/** The viewer's own run groups for the open SE Analyze rows, through Zero or one REST read. */
export function useAnalyzeRunOwnership(viewer: Identity, source: BenchmarkSource, runIds: ReadonlySet<string>) {
  const enabled = source.kind === "custom" && runIds.size > 0;
  const rows = useZeroRunGroupList(source, enabled);
  const zeroOwners = useMemo(() => {
    if (!Array.isArray(rows)) return undefined;
    const owners = new Map<string, string>();
    for (const row of rows) {
      const parsed = submitterFields.safeParse(row.summary);
      if (parsed.success && parsed.data.group_id === row.groupId) owners.set(row.groupId, parsed.data.submitted_by);
    }
    return owners;
  }, [rows]);

  const client = useQueryClient();
  const queryKey = [...customBenchmarkKeys.detail(viewer.userId, source.id), "analyze-owned-run-groups", viewer.role];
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

  const owned = useMemo(() => {
    if (!enabled || resetting || refused) return undefined;
    if (complete) return new Set([...zeroOwners].filter(([, owner]) => owner === viewer.userId).map(([id]) => id));
    return viaRest && rest.data ? new Set(rest.data) : undefined;
  }, [enabled, resetting, refused, complete, zeroOwners, viewer.userId, viaRest, rest.data]);

  return { owned, error: enabled && (viaRest || refused) ? rest.error : null, refresh: viaRest ? rest.refetch : undefined };
}
