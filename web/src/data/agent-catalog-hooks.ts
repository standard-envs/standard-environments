"use client";

import { useQuery } from "@tanstack/react-query";

import { fetchAgentCatalog } from "./agent-catalog-client";

export function useAgentCatalog(userId: string) {
  return useQuery({
    queryKey: ["agent-catalog", userId],
    queryFn: ({ signal }) => fetchAgentCatalog(signal),
    staleTime: 60_000,
  });
}
