"use client";

import { useQuery } from "@tanstack/react-query";

import { fetchWorkflowLanes, workflowKeys } from "@/data/workflow-runs-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

/** Read lane counts and newest runs, then refresh on workflow folder notices. */
export function useWorkflowLanes(workflowId: string, userId: string) {
  const key = workflowKeys.lanes(userId, workflowId);
  const lanes = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchWorkflowLanes(workflowId, signal),
  });
  // Review, shown invalid: "send a folder notice per batch". STA-1610 keeps batch
  // updates on the open run and uses folder notices for run starts, ends and reopens.
  useLiveSubjects([liveSubject.traceFolder(workflowId)], key);
  return lanes;
}
