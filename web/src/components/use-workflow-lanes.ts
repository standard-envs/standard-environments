"use client";

import { useQuery } from "@tanstack/react-query";

import { fetchWorkflowLanes, workflowKeys } from "@/data/workflow-runs-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

/** A workflow's lanes with their counts and newest run, re-read when a run starts or ends. */
export function useWorkflowLanes(workflowId: string, userId: string, owned: boolean) {
  const key = workflowKeys.lanes(userId, workflowId);
  const lanes = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchWorkflowLanes(workflowId, signal),
  });
  useLiveSubjects(
    [liveSubject.traceFolder(workflowId), owned ? liveSubject.gatewayCalls(userId) : null],
    key,
  );
  return lanes;
}
