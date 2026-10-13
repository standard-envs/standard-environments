"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import { rereadAfterDelete } from "@/data/delete-reread";
import type { Run } from "@/data/runs-client";
import { deleteOwnerRuns, previewOwnerRunDeletion } from "@/data/skill2env-client";
import { useIdentity } from "@/lib/identity";

import { errorText } from "./delete-notes";

/** A ⋯ menu on one of the viewer's own finished runs: Delete run…, previewed then
    confirmed in place; another user's run shows no menu. */
export function RunDeleteMenu({ run }: { run: Run }) {
  const { identity, capabilities } = useIdentity();
  const queryClient = useQueryClient();
  const [token, setToken] = useState<string | null>(null);
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  if (!capabilities.canWrite || run.submittedBy !== identity.userId) return null;

  /** Asks the server which of this run's records a delete would take. */
  async function start() {
    setBusy(true);
    setError(undefined);
    try {
      const preview = await previewOwnerRunDeletion([run.jobId]);
      if (preview.job_ids.includes(run.jobId)) setToken(preview.preview_token);
      else setError("This run cannot be deleted yet.");
    } catch (failure) {
      setError(errorText(failure, "Delete preview failed"));
    } finally {
      setBusy(false);
    }
  }

  /** Deletes the previewed run, then rereads the lists it appeared in. */
  async function confirm() {
    if (!token) return;
    setBusy(true);
    try {
      const result = await deleteOwnerRuns(token);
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
          items={[{ label: "Delete run…", tone: "danger", onSelect: () => void start() }]}
        />
      )}
      {error ? (
        <span role="alert" className="text-[11px] text-err">
          {error}
        </span>
      ) : null}
    </span>
  );
}
