"use client";

import { useMarkContent } from "@/lib/page-reads";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  PURGEABLE_STATUSES,
  RunPurgeRequestError,
  type PurgeableStatus,
  type RunPurgeFilter,
  type RunPurgePreview,
  type RunPurgeResult,
} from "@/data/run-purge-client";
import { useExecuteRunPurge, usePreviewRunPurge } from "@/data/run-purge-hooks";
import { formatBytes } from "@/lib/utils";

const ALL_LANES = "";

function runs(count: number): string {
  return count === 1 ? "1 run" : `${count} runs`;
}

function errorText(error: Error): string {
  if (error instanceof RunPurgeRequestError && error.code === "purge_preview_expired") {
    return "That preview is no longer valid. Preview again, then confirm.";
  }
  return error.message;
}

function PreviewSummary({ preview }: { preview: RunPurgePreview }) {
  if (preview.total === 0) {
    return (
      <p role="status" className="font-mono text-[11px] text-faint">
        No run matches. A run is never eligible while it is under 24 hours old,
        holds a graded trial, or feeds a regrade that is still going.
      </p>
    );
  }
  return (
    <div className="space-y-2">
      <p role="status" className="text-[12.5px]">
        {runs(preview.total)} eligible.{" "}
        {preview.truncated
          ? `One purge acts on ${preview.jobIds.length}; preview again for the rest.`
          : null}{" "}
        About {formatBytes(preview.localBytesEstimate)} of local files.
      </p>
      <table className="w-full max-w-md text-left">
        <thead className="border-y border-border-soft bg-elev text-[10.5px] text-faint">
          <tr>
            <th className="px-3 py-2 font-medium">Lane</th>
            <th className="px-3 py-2 font-medium">Status</th>
            <th className="px-3 py-2 text-right font-medium">Runs</th>
          </tr>
        </thead>
        <tbody className="font-mono text-[11px]">
          {preview.counts.map((row) => (
            <tr key={`${row.lane}/${row.status}`} className="border-b border-border-soft">
              <td className="px-3 py-1.5">{row.lane}</td>
              <td className="px-3 py-1.5">{row.status}</td>
              <td className="px-3 py-1.5 text-right">{row.count}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ResultSummary({ result }: { result: RunPurgeResult }) {
  const failed = result.outcomes.filter((outcome) => !outcome.purged);
  const purged = result.outcomes.length - failed.length;
  return (
    <div className="space-y-2">
      <p role="status" className="font-mono text-[11px] text-ok">
        Purged {runs(purged)} · {formatBytes(result.localBytesFreed)} of local
        files · {result.bucketObjectsDeleted} bucket objects · audit{" "}
        {result.purgeId.slice(0, 8)}
      </p>
      {failed.length > 0 ? (
        <div
          role="alert"
          className="rounded-[var(--radius)] border border-err bg-err-dim p-2 font-mono text-[11px] text-err"
        >
          <p>{runs(failed.length)} not purged:</p>
          <ul className="mt-1 list-disc pl-4">
            {failed.map((outcome) => (
              <li key={outcome.jobId}>
                {outcome.jobId.slice(0, 8)}
                {outcome.failedStep ? ` · ${outcome.failedStep} step` : ""}
                {outcome.reason ? ` · ${outcome.reason}` : ""}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

export function FailedRuns() {
  const [statuses, setStatuses] = useState<readonly PurgeableStatus[]>(
    PURGEABLE_STATUSES,
  );
  const [lane, setLane] = useState(ALL_LANES);
  const [olderThanDays, setOlderThanDays] = useState("0");
  // Lanes are read off an all-lanes preview, so a new lane needs no edit here.
  const [knownLanes, setKnownLanes] = useState<readonly string[]>([]);
  const [confirming, setConfirming] = useState(false);
  const preview = usePreviewRunPurge();
  const purge = useExecuteRunPurge();
  // The form is the content: it shows at once.
  useMarkContent(true);

  const days = Number(olderThanDays);
  // `Number("")` is 0, the widest cutoff, so a cleared box is not a number here.
  const validDays =
    olderThanDays.trim() !== "" && Number.isInteger(days) && days >= 0 && days <= 36500;
  const acts = preview.data?.jobIds.length ?? 0;
  // A running purge cannot be undone, so the filter holds still until it answers.
  const locked = purge.isPending;

  // A changed filter no longer describes the preview on screen, so both go.
  function changed() {
    preview.reset();
    if (purge.isError) purge.reset();
    setConfirming(false);
  }

  function runPreview() {
    const filter: RunPurgeFilter = {
      statuses,
      lanes: lane === ALL_LANES ? null : [lane],
      olderThanDays: days,
    };
    if (purge.isError) purge.reset();
    setConfirming(false);
    preview.mutate(filter, {
      onSuccess: (data) => {
        if (filter.lanes === null) {
          setKnownLanes([...new Set(data.counts.map((row) => row.lane))]);
        }
      },
    });
  }

  function confirmPurge() {
    if (!preview.data) return;
    purge.mutate(preview.data.previewToken, {
      // The token is spent either way; the next purge needs a new preview.
      onSettled: () => {
        preview.reset();
        setConfirming(false);
      },
    });
  }

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Remove the files of failed and cancelled runs. The run rows stay, so
        spend, retry chains and run-group history do not change, and a purged
        run leaves the runs list. Succeeded runs are never touched. The files
        cannot be brought back.
      </p>

      <section className="surface-card space-y-3 p-4">
        <h2 className="text-[12.5px] font-medium">Filter</h2>
        <div className="flex flex-wrap items-end gap-4 text-[12px]">
          <fieldset className="flex gap-3">
            <legend className="mb-1 text-[10.5px] text-faint">Status</legend>
            {PURGEABLE_STATUSES.map((status) => (
              <label key={status} className="flex items-center gap-1.5">
                <input
                  type="checkbox"
                  disabled={locked}
                  checked={statuses.includes(status)}
                  onChange={(event) => {
                    setStatuses(
                      PURGEABLE_STATUSES.filter((each) =>
                        each === status ? event.target.checked : statuses.includes(each),
                      ),
                    );
                    changed();
                  }}
                />
                {status}
              </label>
            ))}
          </fieldset>
          <label className="grid gap-1">
            <span className="text-[10.5px] text-faint">Lane</span>
            <select
              value={lane}
              disabled={locked}
              onChange={(event) => {
                setLane(event.target.value);
                changed();
              }}
              className="input"
            >
              <option value={ALL_LANES}>All lanes</option>
              {knownLanes.map((each) => (
                <option key={each} value={each}>
                  {each}
                </option>
              ))}
            </select>
          </label>
          <label className="grid gap-1">
            <span className="text-[10.5px] text-faint">
              Finished at least (days ago)
            </span>
            <input
              type="number"
              min="0"
              max="36500"
              step="1"
              disabled={locked}
              value={olderThanDays}
              onChange={(event) => {
                setOlderThanDays(event.target.value);
                changed();
              }}
              className="input w-24"
            />
          </label>
          <Button
            variant="primary"
            disabled={
              locked || preview.isPending || statuses.length === 0 || !validDays
            }
            onClick={runPreview}
          >
            {preview.isPending ? "Counting…" : "Preview"}
          </Button>
        </div>
        <p className="text-[11.5px] text-faint">
          0 days means the 24-hour minimum. Nothing is removed by a preview.
        </p>
      </section>

      {preview.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {errorText(preview.error)}
        </p>
      ) : null}

      {preview.data ? (
        <section className="surface-card space-y-3 p-4">
          <h2 className="text-[12.5px] font-medium">Preview</h2>
          <PreviewSummary preview={preview.data} />
          {acts === 0 ? null : confirming ? (
            <div className="flex flex-wrap items-center gap-2 text-[12.5px]">
              <span>
                Remove the files of {runs(acts)}? This cannot be undone.
              </span>
              <Button
                variant="danger"
                disabled={purge.isPending}
                onClick={confirmPurge}
              >
                {purge.isPending ? "Purging…" : `Yes, purge ${runs(acts)}`}
              </Button>
              <Button disabled={purge.isPending} onClick={() => setConfirming(false)}>
                Cancel
              </Button>
            </div>
          ) : (
            <Button variant="danger" onClick={() => setConfirming(true)}>
              Purge {runs(acts)}…
            </Button>
          )}
        </section>
      ) : null}

      {purge.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {errorText(purge.error)}
        </p>
      ) : null}
      {purge.data ? (
        <section className="surface-card space-y-2 p-4">
          <h2 className="text-[12.5px] font-medium">Last purge</h2>
          <ResultSummary result={purge.data} />
        </section>
      ) : null}
    </div>
  );
}
