"use client";

import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";

import { DatasetRequestError } from "@/data/dataset-client";
import { fetchRefinementStatus } from "@/data/refinement-status-client";
import { useMarkContent } from "@/lib/page-reads";

type Availability = "on" | "off" | "refused";

/** Read the status as an answer to keep; a refusal is one, so only a read that got no answer throws. */
async function readAvailability(signal: AbortSignal): Promise<Availability> {
  try {
    return (await fetchRefinementStatus(signal)).configured ? "on" : "off";
  } catch (error) {
    if (error instanceof DatasetRequestError && [401, 403].includes(error.status)) return "refused";
    throw error;
  }
}

/** Mount the lists and their live subscriptions while the last answer is on; a failed refresh only adds an alert. */
export function RefinementAvailability({ userId, children }: { userId: string; children: ReactNode }) {
  const status = useQuery({
    queryKey: ["refinement-status", userId],
    queryFn: ({ signal }) => readAvailability(signal),
    refetchOnMount: "always",
    retry: false,
  });
  const answer = status.isFetchedAfterMount ? status.data : undefined;
  const failed = status.isFetchedAfterMount && status.isError;
  useMarkContent(answer === undefined ? failed : answer !== "on");

  let content: ReactNode = null;
  if (answer === "on") {
    content = children;
  } else if (answer === "off") {
    content = <p role="status" className="p-4 text-xs text-muted">Refinement is not switched on yet.</p>;
  } else if (answer === "refused") {
    content = <p role="alert" className="p-4 text-xs text-err">You don’t have access to refinements.</p>;
  } else if (!failed) {
    content = <p role="status" className="p-4 text-xs text-muted">Loading refinement status…</p>;
  }
  return (
    <>
      {failed ? (
        <div role="alert" className="flex items-center gap-3 p-4 text-xs text-err">
          {answer === undefined ? "Could not read refinement status." : "Could not refresh refinement status."}
          <button type="button" className="button-secondary" onClick={() => void status.refetch()}>Retry</button>
        </div>
      ) : null}
      {content}
    </>
  );
}
