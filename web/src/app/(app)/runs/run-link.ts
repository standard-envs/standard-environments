import { isActiveRunStatus, type Run } from "@/data/runs-client";

/** True when this viewer submitted the run. Anonymous rows are never "own". */
export function isOwnRun(run: Run, viewerUserId: string): boolean {
  return run.submittedBy !== null && run.submittedBy === viewerUserId;
}

/**
 * Where a run row goes when it is clicked, or `null` for a row that goes
 * nowhere (principal plan, 139-B.2).
 *
 * Three destinations, in the order they win:
 *
 *   1. **Own run still in flight → `/tasks/{taskId}`.** The workbench
 *      re-enters the live view through its own `/jobs/active` resolver, which
 *      is the only surface that can reattach to a stream. This beats the
 *      trial link even when a trial id already exists, because a trial page
 *      for a half-finished run shows the ingested record, not the run.
 *   2. **An ingested trial → `/trials/{id}`.** The finished record.
 *   3. **Anything else → `null`.** A stranger's running job is an activity
 *      row: the stream is authorized to submitter-or-admin
 *      (`services/trial_stream.py`), so a link would only ever 403. Rendering
 *      it unlinked is the honest shape of "visible, not readable".
 */
export function runHref(run: Run, viewerUserId: string): string | null {
  const own = isOwnRun(run, viewerUserId);
  if (own && isActiveRunStatus(run.status) && run.taskId !== null) {
    return `/tasks/${run.taskId}`;
  }
  const trialId = run.trialIds[0];
  if (trialId !== undefined) return `/trials/${trialId}`;
  if (own && run.taskId !== null) return `/tasks/${run.taskId}`;
  return null;
}
