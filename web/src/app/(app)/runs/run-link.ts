import { isActiveRunStatus, type Run } from "@/data/runs-client";

/** True when this viewer submitted the run. Anonymous rows are never "own". */
export function isOwnRun(run: Run, viewerUserId: string): boolean {
  return run.submittedBy !== null && run.submittedBy === viewerUserId;
}

/** Return an exact job route, ingested trial route, or no readable destination. */
export function runHref(run: Run, viewerUserId: string): string | null {
  const own = isOwnRun(run, viewerUserId);
  if (own && isActiveRunStatus(run.status) && run.taskId !== null) {
    return `/tasks/${run.taskId}?job=${encodeURIComponent(run.jobId)}`;
  }
  const trialId = run.trialIds[0];
  if (trialId !== undefined) return `/trials/${trialId}`;
  if (own && run.taskId !== null) {
    return `/tasks/${run.taskId}?job=${encodeURIComponent(run.jobId)}`;
  }
  return null;
}

/** Logs stay owner-scoped even when a completed trial is public. */
export function runLogsHref(run: Run, viewerUserId: string): string | null {
  return isOwnRun(run, viewerUserId) && run.taskId !== null
    ? `/tasks/${run.taskId}?job=${encodeURIComponent(run.jobId)}`
    : null;
}
