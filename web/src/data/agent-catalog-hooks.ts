"use client";

import { useQuery } from "@tanstack/react-query";

import { fetchAgentCatalog } from "./agent-catalog-client";

/** Fetch the public harness catalog; callers may disable it outside launch pickers. */
export function useAgentCatalog(userId: string, enabled = true) {
  return useQuery({
    queryKey: ["agent-catalog", userId],
    queryFn: ({ signal }) => fetchAgentCatalog(signal),
    staleTime: 60_000,
    enabled,
  });
}
