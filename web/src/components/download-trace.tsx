"use client";

import { useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { ApiRequestError } from "@/data/client";
import { fetchTrialTraceDownload } from "@/data/trial-stream";
import { saveBlob } from "@/lib/download";
import { cn } from "@/lib/utils";

/** Download a recorded artifact and show a retryable error on failure. */
export function DownloadTrace({
  trialId,
  name,
  label,
  title,
  taskLog,
}: {
  trialId: string;
  name: string;
  label: string;
  title?: string;
  /** *name* is the log the task names. */
  taskLog?: boolean;
}) {
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");
  const [error, setError] = useState<string | null>(null);

  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <button
        type="button"
        title={title}
        disabled={state === "busy"}
        onClick={async () => {
          setState("busy");
          setError(null);
          try {
            const file = await fetchTrialTraceDownload(trialId, name, undefined, { taskLog });
            saveBlob(file.filename, file.blob);
            setState("idle");
          } catch (cause) {
            setError(cause instanceof ApiRequestError && cause.status === 402 ? cause.message : null);
            setState("failed");
          }
        }}
        className={cn(
          "shrink-0 text-xs font-semibold",
          state === "failed" ? "text-err" : "text-faint hover:text-muted",
        )}
      >
        {state === "busy" ? "downloading…" : state === "failed" && !error ? "download failed" : label}
      </button>
      {error ? (
        <span role="alert" className="text-xs text-err">
          <CreditRefusalText text={error} />
        </span>
      ) : null}
    </span>
  );
}
