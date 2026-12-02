"use client";

import { Download } from "@/components/run-folder";
import { fetchApiTrial } from "@/data/client";
import {
  failureReasonSentence,
  referenceFailureMeaning,
} from "@/data/failure-reasons";
import { fetchTrialFileDownload, fetchTrialFiles } from "@/data/trial-stream";
import { cn } from "@/lib/utils";

//: 2026-12-01, STA-67: a 1,025-step trial issues 2,050 listings; four workers
//: bound the fan-out without serializing every step.
const STEP_LISTING_BATCH = 4;

/** Find a step's verifier log from the run folder, refusing an ambiguous scan. */
async function findStepVerifierLog(
  trialId: string,
  folder: string,
): Promise<string | null> {
  const steps = await fetchTrialFiles(trialId, `${folder}/steps`);
  if (steps.unavailable || steps.truncated) return null;
  const queue = [...steps.directories];
  const withStdout: string[] = [];
  let stop = false;
  let incomplete = false;
  const worker = async () => {
    try {
      while (!stop) {
        const step = queue.shift();
        if (step === undefined) return;
        const listing = await fetchTrialFiles(trialId, step);
        if (listing.unavailable || listing.truncated) {
          incomplete = true;
          stop = true;
          return;
        }
        for (const dir of listing.directories) {
          if (stop) return;
          if (!dir.endsWith("/verifier")) continue;
          const verifier = await fetchTrialFiles(trialId, dir);
          if (verifier.unavailable || verifier.truncated) {
            incomplete = true;
            stop = true;
            return;
          }
          if (
            verifier.files.some((file) =>
              file.path.endsWith("/test-stdout.txt"),
            )
          ) {
            withStdout.push(dir);
            if (withStdout.length > 1) {
              stop = true;
              return;
            }
          }
        }
      }
    } catch (failure) {
      stop = true;
      throw failure;
    }
  };
  await Promise.all(Array.from({ length: STEP_LISTING_BATCH }, worker));
  return !incomplete && withStdout.length === 1
    ? `${withStdout[0]}/test-stdout.txt`
    : null;
}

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
      <span className="section-label block text-err">{heading}</span>
      {meaning ? (
        <p className="text-[11.5px] leading-relaxed text-muted">{meaning}</p>
      ) : null}
      {message ? (
        <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded border border-err/40 bg-err-dim px-2 py-1.5 font-mono text-[11px] text-err">
          {message}
        </pre>
      ) : null}
      {stage === "grader" && trialId && canReadRunFolder ? (
        <div>
          <Download
            label="Download verifier log"
            fetchFile={async () => {
              /** Read the failed trial's verifier log, discovering a step folder. */
              // The run folder is job-relative: the trial's own directory prefixes it.
              const trial = await fetchApiTrial(trialId, devUserId);
              if (!trial.trial_name) throw new Error("no trial folder");
              const root = `${trial.trial_name}/verifier/test-stdout.txt`;
              try {
                return await fetchTrialFileDownload(trialId, root);
              } catch (error) {
                // Only a missing root log falls back; a 5xx or network error must
                // not substitute a differently scoped step log.
                const status =
                  error instanceof Error
                    ? (error as Error & { status?: number }).status
                    : undefined;
                if (status !== 404) throw error;
                const path = await findStepVerifierLog(trialId, trial.trial_name);
                if (path === null) throw error;
                return fetchTrialFileDownload(trialId, path);
              }
            }}
          />
        </div>
      ) : null}
    </div>
  );
}
