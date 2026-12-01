/**
 * What a failed run's reason means, in one registry: the runs page and a run
 * group's failure trace read the same sentence for the same code.
 */

/** The server's failure reason codes, each as the sentence a reader needs. */
const FAILURE_REASON_LABEL: Readonly<Record<string, string>> = {
  agent_environment_error: "The agent environment failed before a score could be recorded.",
  agent_execution: "The agent stopped before grading completed.",
  batch_job_failed: "The phase's Batch VM exited with an error before finishing.",
  bundle_unavailable: "The task bundle could not be prepared.",
  credential_configuration: "The run credential configuration is invalid.",
  credential_unusable: "A required run credential is unavailable.",
  environment_configuration: "The selected execution environment is unavailable.",
  grader_exception: "The grader raised an error; its text is shown with this failure.",
  grader_transport: "The grader could not complete because its connection failed.",
  prelaunch_cleanup: "Prior run cleanup could not be completed.",
  provider_unavailable:
    "The model provider failed or dropped the connection during the run.",
  rate_limit: "The model provider rate-limited the run.",
  run_result_missing: "The run ended without a readable result.",
  runner_transport: "The run could not be started or monitored reliably.",
  task_secret_missing:
    "A secret this task declares is not saved; add it in Settings > Credentials.",
  source_evidence_invalid: "The retained grading evidence is unavailable or invalid.",
  verifier_not_scored: "The verifier did not score the run.",
};

/** *reason*'s sentence; an unknown code still says the run failed. */
export function failureReasonSentence(reason: string | null | undefined): string {
  if (reason && Object.hasOwn(FAILURE_REASON_LABEL, reason)) {
    return FAILURE_REASON_LABEL[reason];
  }
  return "The run failed for an unrecognized reason.";
}

/** Grader refusals that name the task's own reference solution failing. */
const REFERENCE_FAILURE_MARKS: readonly string[] = [
  "the reference fails",
  "the reference failed",
  "reference solution fails",
  "reference solution failed",
  "reference solution does not pass",
];

/** What a refusal naming the reference solution means for every reader of it. */
export const REFERENCE_FAILURE_MEANING =
  "The task's own reference solution fails this check in this environment, so the grader cannot score any attempt: this is a task defect, not the agent's result. Fix the task's tests or environment, then grade the attempt again.";

/** A line a grader emits as its own refusal or error, never quoted prose. */
const GRADER_FAILURE_LINE =
  /^(?:\[[^\]\n]+\]\s+(?:NOT SCORED|HARD FAIL)\b|HARD FAIL\b)/i;
/** Server-added prefixes: the failing step and the exception type. */
const STEP_PREFIX = /^step .+?:\s+/;
const EXCEPTION_PREFIX = /^[A-Z][\w.]*(?:Error|Exception):\s+/;
/** Quoted spans, dropped before the reference phrase is read on that line. */
const QUOTED_SPAN =
  /(?<!\w)'[^'\n]*'(?!\w)|"[^"\n]*"|‘[^’\n]*’|“[^”\n]*”|`[^`\n]*`/g;
/** A refusal that explicitly says the reference failure was not confirmed. */
const NEGATED_REFERENCE =
  /\b(?:could not|cannot|can't|not)\s+(?:confirm|verify|establish)\b|\bno evidence\b|\bdid not fail\b/i;


/** The reference-failure meaning when a grading phase reports *message*; null otherwise.
 * Review (2026-12-01), shown out of scope: the server stores no reference-failure
 * field and STA-67's ruling barred a new ingest heuristic, so the stored message
 * is the only fact this reads.
 */
export function referenceFailureMeaning(
  message: string | null | undefined,
  phase: string | null | undefined,
  reason: string | null | undefined,
): string | null {
  // The stored code proves grading was refused, the phase proves where; only then
  // does the grader's own text say the task's reference failed.
  if (phase !== "grader" && phase !== "verifier") return null;
  if (reason !== "verifier_not_scored" || !message) return null;
  const graderLines = message
    .split(/\r?\n/)
    .map((line) => line.trim())
    .map((line) => {
      let rest = line;
      for (;;) {
        const stripped = rest.replace(STEP_PREFIX, "").replace(EXCEPTION_PREFIX, "");
        if (stripped === rest) return rest;
        rest = stripped;
      }
    })
    .filter((line) => GRADER_FAILURE_LINE.test(line))
    .map((line) => line.replace(QUOTED_SPAN, " ").toLowerCase());
  return graderLines.some((line) =>
    REFERENCE_FAILURE_MARKS.some((mark) => {
      const at = line.indexOf(mark);
      const before = line.slice(Math.max(0, at - 40), at);
      const clause = before.split(/[;:]|because|\.(?:\s|$)/).pop() ?? "";
      return at >= 0 && !NEGATED_REFERENCE.test(clause);
    }),
  )
    ? REFERENCE_FAILURE_MEANING
    : null;
}
