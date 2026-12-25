"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { collectedRunHref } from "@/app/(app)/tasks/workflows/workflow-addresses";
import { Failure } from "@/components/workflow-refinement";
import { WorkflowRuns } from "@/components/workflow-runs";
import {
  fetchRefinementSessions,
  refinementSessionsKey,
  turnRefinementSessions,
} from "@/data/refinement-sessions-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";

/** The admins' section of the sessions collected of everybody's refinement jobs: a switch and the runs, to read only. */
export function RefinementSessions({ userId }: { userId: string }) {
  const client = useQueryClient();
  const key = refinementSessionsKey(userId);
  const kept = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchRefinementSessions(signal) });
  const workflowId = kept.data?.workflow_id ?? null;
  useLiveSubjects([liveSubject.traceFolder(workflowId)], key);
  useMarkContent(queryView(kept, { keepsData: true }) === "content");
  const turn = useMutation({
    mutationFn: turnRefinementSessions,
    onSuccess: (stored) => client.setQueryData(key, stored),
  });
  return (
    <section aria-label="Refinement sessions" className="surface-card mb-4 overflow-hidden">
      <div className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <span className="section-label">Refinement sessions</span>
        {kept.data ? (
          <label className="ml-auto flex items-center gap-1.5 text-[12px]">
            <input
              type="checkbox"
              checked={kept.data.collecting}
              disabled={turn.isPending}
              onChange={(event) => turn.mutate(event.target.checked)}
            />
            {turn.isPending ? "Saving…" : "Collect sessions"}
          </label>
        ) : null}
      </div>
      <div className="space-y-3 p-4">
        <p className="text-[12.5px] text-muted">
          While collecting is on, the agents&apos; sessions of everybody&apos;s refinements and evals are kept here for
          admins to read, and nothing here is refined.
        </p>
        {turn.isError ? <Failure text="Could not change whether sessions are collected." /> : null}
        {kept.isError ? (
          <Failure text="Could not load the refinement sessions." onRetry={() => void kept.refetch()} />
        ) : null}
        {workflowId ? (
          <WorkflowRuns workflowId={workflowId} userId={userId} owned={false} linked={false} runHref={collectedRunHref} />
        ) : null}
      </div>
    </section>
  );
}
