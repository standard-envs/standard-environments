"use client";

import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import { useZeroHarnessCatalog } from "@/lib/zero-reads";

import { catalogFromRows, fetchAgentCatalog } from "./agent-catalog-client";

/** The public harness catalog from the stored rows Zero syncs, or REST when no replica
 *  answers; callers may disable it outside launch pickers. */
export function useAgentCatalog(userId: string, enabled = true) {
  const rows = useZeroHarnessCatalog(enabled);
  const replica = useMemo(/** The stored rows as REST answers them. */ () =>
    Array.isArray(rows) ? catalogFromRows(rows) : undefined, [rows]);
  const rest = useQuery({
    queryKey: ["agent-catalog", userId],
    queryFn: ({ signal }) => fetchAgentCatalog(signal),
    staleTime: 60_000,
    enabled: enabled && rows !== ZERO_PENDING && replica === undefined,
  });
  return { ...rest, ...zeroQueryStatus(replica !== undefined, rest, rows === ZERO_PENDING), data: replica ?? rest.data };
}
