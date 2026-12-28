"use client";

import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";

import { fetchRefinementStatus } from "@/data/refinement-status-client";
import { useMarkContent } from "@/lib/page-reads";

/** Read service configuration before mounting the lists and their live subscriptions. */
export function RefinementAvailability({ userId, children }: { userId: string; children: ReactNode }) {
  const status = useQuery({
    queryKey: ["refinement-status", userId],
    queryFn: ({ signal }) => fetchRefinementStatus(signal),
    refetchOnMount: "always",
    retry: false,
  });
  const loading = status.isFetching || !status.isFetchedAfterMount;
  useMarkContent(!loading && (status.isError || status.data?.configured === false));
  if (loading) return <p role="status" className="p-4 text-xs text-muted">Loading refinement status…</p>;
  if (status.isError) {
    return (
      <div role="alert" className="flex items-center gap-3 p-4 text-xs text-err">
        Could not read refinement status.
        <button type="button" className="button-secondary" onClick={() => void status.refetch()}>Retry</button>
      </div>
    );
  }
  if (!status.data?.configured) return <p role="status" className="p-4 text-xs text-muted">Refinement is not switched on yet.</p>;
  return children;
}
