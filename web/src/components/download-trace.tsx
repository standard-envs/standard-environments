"use client";

import { useState } from "react";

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

  return (
    <button
      type="button"
      title={title}
      disabled={state === "busy"}
      onClick={async () => {
        setState("busy");
        try {
          const file = await fetchTrialTraceDownload(trialId, name, undefined, { taskLog });
          saveBlob(file.filename, file.blob);
          setState("idle");
        } catch {
          setState("failed");
        }
      }}
      className={cn(
        "shrink-0 text-xs font-semibold",
        state === "failed" ? "text-err" : "text-faint hover:text-muted",
      )}
    >
      {state === "busy" ? "downloading…" : state === "failed" ? "download failed" : label}
    </button>
  );
}
