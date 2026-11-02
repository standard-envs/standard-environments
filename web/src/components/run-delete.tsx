"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import { forgetDeletedRuns, rereadAfterDelete } from "@/data/delete-reread";
import { ACTIVE_RUN_STATUSES, type Run } from "@/data/runs-client";
import { deleteOwnerRuns, previewOwnerRunDeletion } from "@/data/skill2env-client";
import { useIdentity } from "@/lib/identity";

import { errorText } from "./delete-notes";
import { useRunHumanReview } from "./human-review-run";

/** Render the run row's actions: any finished run of a task opens that task's review, and
 * only writable, owned, finished runs offer deletion, previewed and confirmed in place. */
export function RunDeleteMenu({ run }: { run: Run }) {
  const { identity, capabilities } = useIdentity();
  const review = useRunHumanReview(run);
  const queryClient = useQueryClient();
  const [token, setToken] = useState<string | null>(null);
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const canDelete = capabilities.canWrite && run.submittedBy === identity.userId
    && !ACTIVE_RUN_STATUSES.has(run.status);

  /** Asks the server to preview this run's delete; it refuses (409) a run it will not delete. */
  async function start() {
    setBusy(true);
    setError(undefined);
    try {
      setToken((await previewOwnerRunDeletion([run.jobId])).preview_token);
    } catch (failure) {
      setError(errorText(failure, "Delete preview failed"));
    } finally {
      setBusy(false);
    }
  }

  /** Deletes the previewed run, drops its cached job and trial reads, then rereads the lists. */
  async function confirm() {
    if (!token) return;
    setBusy(true);
    try {
      const result = await deleteOwnerRuns(token);
      const deleted = result.deleted_job_ids.includes(run.jobId);
      await forgetDeletedRuns(queryClient, identity.userId, result.deleted_job_ids, deleted ? run.trialIds : []);
      if (result.failed_job_ids.includes(run.jobId))
        setError("The run failed to delete; Delete again to retry.");
    } catch (failure) {
      setError(errorText(failure, "Delete failed"));
    } finally {
      setToken(null);
      setBusy(false);
    }
    await rereadAfterDelete(queryClient);
  }

  const trials = run.trialIds.length;
  return (
    <span className="flex flex-wrap items-center gap-1.5">
      {token ? (
        <>
          <span className="text-[11px] text-muted">
            Delete this run and its {trials} trial{trials === 1 ? "" : "s"}?
          </span>
          <Button size="sm" variant="danger" disabled={busy} onClick={() => void confirm()}>
            Delete run
          </Button>
          <Button size="sm" variant="ghost" autoFocus disabled={busy} onClick={() => setToken(null)}>
            Keep
          </Button>
        </>
      ) : (
        <RowMenu
          label={`Actions for run ${run.jobId.slice(0, 8)}`}
          disabled={busy}
          items={[
            ...(review.item ? [review.item] : []),
            ...(canDelete ? [{ label: "Delete run…", tone: "danger" as const, onSelect: () => void start() }] : []),
          ]}
        />
      )}
      {review.view}
      {error ? (
        <span role="alert" className="text-[11px] text-err">
          {error}
        </span>
      ) : null}
    </span>
  );
}
