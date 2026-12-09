import { isActiveRunStatus, type Run } from "@/data/runs-client";

/** Open a job on the task it ran, or leave an unattributed job unlinked. */
export function taskJobHref(jobId: string, taskId: string | null | undefined): string | null {
  return taskId ? `/tasks/${taskId}?job=${encodeURIComponent(jobId)}` : null;
}

/** True when this viewer submitted the run. Anonymous rows are never "own". */
export function isOwnRun(run: Run, viewerUserId: string): boolean {
  return run.submittedBy !== null && run.submittedBy === viewerUserId;
}

/** Return an exact job route, ingested trial route, or no readable destination. */
export function runHref(run: Run, viewerUserId: string): string | null {
  const own = isOwnRun(run, viewerUserId);
  if (own && isActiveRunStatus(run.status) && run.taskId !== null) {
    return taskJobHref(run.jobId, run.taskId);
  }
  const trialId = run.trialIds[0];
  if (trialId !== undefined) return `/trials/${trialId}`;
  if (own && run.taskId !== null) {
    return taskJobHref(run.jobId, run.taskId);
  }
  return null;
}

/** Logs stay owner-scoped even when a completed trial is public. */
export function runLogsHref(run: Run, viewerUserId: string): string | null {
  return isOwnRun(run, viewerUserId) && run.taskId !== null
    ? taskJobHref(run.jobId, run.taskId)
    : null;
}
