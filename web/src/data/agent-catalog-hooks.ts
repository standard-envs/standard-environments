"use client";

import { useQuery } from "@tanstack/react-query";

import { fetchAgentCatalog } from "./agent-catalog-client";

export function useAgentCatalog(devUserId: string) {
  return useQuery({
    queryKey: ["agent-catalog", devUserId],
    queryFn: ({ signal }) => fetchAgentCatalog(devUserId, signal),
    staleTime: 60_000,
  });
}
