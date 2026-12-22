import { isActiveRunStatus, type Run } from "@/data/runs-client";

/** A trial URL or a workbench candidate awaiting an exact authority read. */
export type RunDestination = string | { taskId: string; jobId?: never } | { jobId: string; taskId?: string };

/** Open a job on the task it ran, or leave an unattributed job unlinked. */
export function taskJobHref(jobId: string, taskId: string | null | undefined): string | null {
  return taskId ? `/tasks/${taskId}?job=${encodeURIComponent(jobId)}` : null;
}

/** True when this viewer submitted the run. Anonymous rows are never "own". */
export function isOwnRun(run: Run, viewerUserId: string): boolean {
  return run.submittedBy !== null && run.submittedBy === viewerUserId;
}

/** Choose the current run's workbench candidate or ingested trial. */
export function runDestination(run: Run, viewerUserId: string): RunDestination | null {
  const own = isOwnRun(run, viewerUserId);
  if (own && isActiveRunStatus(run.status) && run.taskId !== null) {
    return { jobId: run.jobId, taskId: run.taskId };
  }
  // A regraded import leaves `trialIds` empty, and its own record still names its trial.
  const trialId = run.trialIds[0] ?? run.imported?.trialId;
  if (trialId !== undefined) return `/trials/${trialId}`;
  if (own && run.taskId !== null) {
    return { jobId: run.jobId, taskId: run.taskId };
  }
  return null;
}

/** Logs stay owner-scoped even when a completed trial is public. */
export function runLogsDestination(run: Run, viewerUserId: string): RunDestination | null {
  return isOwnRun(run, viewerUserId) && run.taskId !== null
    ? { jobId: run.jobId, taskId: run.taskId }
    : null;
}
