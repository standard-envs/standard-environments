"use client";

import { Download } from "@/components/run-folder";
import { ApiRequestError, fetchApiTrial } from "@/data/client";
import {
  failureReasonSentence,
  referenceFailureMeaning,
} from "@/data/failure-reasons";
import { fetchTrialFileDownload } from "@/data/trial-stream";
import { cn } from "@/lib/utils";

/**
 * One failed run's trace: the task and stage it failed at, what that failure
 * means, the stored failure text, and the verifier log the run kept.
 */
export function FailureTrace({
  taskLabel,
  stage,
  reason,
  message,
  trialId,
  devUserId,
  canReadRunFolder,
  className,
}: {
  /** The failed task, when the trace is read outside that task's own row. */
  taskLabel?: string | null;
  /** The stored stage (`agent` or `grader`); null for a failure with none. */
  stage?: "agent" | "grader" | null;
  /** The stored reason code, named beside the stage. */
  reason?: string | null;
  message?: string | null;
  /** The failed trial whose run folder holds the verifier log, when one is known. */
  trialId?: string | null;
  /** The viewer, whose authorized trial read names the trial's run-folder directory. */
  devUserId: string;
  /** True when this viewer may read the trial's run folder (its submitter or an admin). */
  canReadRunFolder?: boolean;
  className?: string;
}) {
  const meaning =
    referenceFailureMeaning(message, stage, reason) ??
    (reason ? failureReasonSentence(reason) : null);
  const heading = [taskLabel, stage ? `${stage} failed` : "run error", reason]
    .filter(Boolean)
    .join(" · ");
  return (
    <div className={cn("grid gap-1", className)}>
      <span className="section-label block">{heading}</span>
      {meaning ? (
        <p className="text-[11.5px] leading-relaxed text-muted">{meaning}</p>
      ) : null}
      {message ? (
        <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded border border-err/40 bg-err-dim px-2 py-1.5 font-mono text-[11px] text-err">
          {message}
        </pre>
      ) : null}
      {stage === "grader" &&
      reason === "verifier_not_scored" &&
      trialId &&
      canReadRunFolder ? (
        <div>
          <Download
            label="Download verifier log"
            fetchFile={async () => {
              // The run folder is job-relative: the trial's own directory prefixes it.
              // A step-scoped failure keeps its log under `steps/<step>/verifier/`.
              const trial = await fetchApiTrial(trialId, devUserId);
              if (!trial.trial_name) throw new Error("no trial folder");
              const step = /^step ([^:]+):/.exec(message ?? "")?.[1];
              const root = trial.trial_name;
              const paths = [
                ...(step ? [`${root}/steps/${step}/verifier/test-stdout.txt`] : []),
                `${root}/verifier/test-stdout.txt`,
              ];
              let last: unknown;
              for (const path of paths) {
                try {
                  return await fetchTrialFileDownload(trialId, path);
                } catch (error) {
                  // Only a missing file moves on; a 5xx or network fault is the answer.
                  if (!(error instanceof ApiRequestError) || error.status !== 404) {
                    throw error;
                  }
                  last = error;
                }
              }
              throw last;
            }}
          />
        </div>
      ) : null}
    </div>
  );
}
