/**
 * What a failed run's reason means, in one registry: the benchmark Runs list and a run
 * group's failure trace read the same sentence for the same code.
 */

/** The server's failure reason codes, each as the sentence a reader needs. */
const FAILURE_REASON_LABEL: Readonly<Record<string, string>> = {
  agent_environment_error: "The agent environment failed before a score could be recorded.",
  agent_execution: "The agent stopped before grading completed.",
  agent_no_model_calls: "No successful model call was recorded.",
  artifact_collection_failed:
    "The agent finished, but its files could not be copied off its machine, so no grader could score them.",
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
    "A saved login this run needs is missing or cannot be used; check it in Settings > Credentials.",
  source_evidence_invalid: "The retained grading evidence is unavailable or invalid.",
  verifier_not_scored: "The verifier did not score the run.",
  verify_checkout_failed:
    "The team repository could not be checked out before grading, so the verifier could not score the team's work.",
};

/** *reason*'s sentence, or null for a code the registry does not name. */
export function knownFailureSentence(reason: string | null | undefined): string | null {
  return reason && Object.hasOwn(FAILURE_REASON_LABEL, reason) ? FAILURE_REASON_LABEL[reason] : null;
}

/** *reason*'s sentence; an unknown code still says the run failed. */
export function failureReasonSentence(reason: string | null | undefined): string {
  return knownFailureSentence(reason) ?? "The run failed for an unrecognized reason.";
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

/** A grader's refusal line, after the server's exception-type wrapper. */
const GRADER_MARKER =
  /^(?:step (?:[^:]|:(?! ))+: )?(?!(?:ERROR|CRITICAL|FATAL|WARN|WARNING|INFO|DEBUG|TRACE|NOTICE|SEVERE|PANIC): )(?:[A-Z][\w.]*: )?(?:\[[^\]\n]+\]\s+)?(?:NOT SCORED|HARD FAIL)\b/;
/** Quoted spans, dropped before the reference phrase is read on that line. */
const QUOTED_SPAN =
  /(?<!\w)'[^'\n]*'(?!\w)|"[^"\n]*"|‘[^’\n]*’|“[^”\n]*”|`[^`\n]*`/g;
/** A refusal that explicitly says the reference failure was not confirmed. */
const NEGATED_REFERENCE =
  /\b(?:could not|couldn't|cannot|can't|not)\s+(?:confirm|verify|establish)\b|\bwas unable to\s+(?:confirm|verify|establish)\b|\bno evidence\b|\bdid not fail\b/i;
/** A later clause that says the reference itself passes now. */
function qualifiesAfter(after: string): boolean {
  for (const qualifier of after.matchAll(/\b(?:but|however)\b([^.;]*)/gi)) {
    const clause = qualifier[1];
    for (const subject of clause.matchAll(
      /\b(?:it|the reference(?: solution)?)\b/gi,
    )) {
      const tail = clause.slice(subject.index + subject[0].length);
      if (/(?:does not|doesn't|did not|didn't|no longer|never)\s+fail\b/i.test(tail)) return true;
      const verb = /\b(?:passes|succeeds|works)\b/i.exec(tail);
      if (!verb) continue;
      const before = tail.slice(0, verb.index);
      const afterVerb = tail.slice(verb.index + verb[0].length);
      if (!/(?:\b(?:never|not)\b|n't|no longer)/i.test(before) &&
          !/^\s*(?:no|not|nothing|zero|none)\b/i.test(afterVerb)) {
        return true;
      }
    }
  }
  return false;
}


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
    /** Drop quoted spans before a marker can match inside one. */
    .map((line) => line.replace(QUOTED_SPAN, " ").trim())
    /** The grader marker on this line, or null. */
    .map((line) => GRADER_MARKER.exec(line))
    /** Keep only lines the grader itself marked. */
    .filter((marker): marker is RegExpExecArray => marker !== null)
    /** The grader's text from its marker on. */
    .map((marker) => marker.input.slice(marker.index).toLowerCase());
  /** Whether one occurrence of *mark* is unqualified on *line*. */
  const hasUnqualifiedMark = (line: string, mark: string): boolean => {
    for (let at = line.indexOf(mark); at >= 0; at = line.indexOf(mark, at + 1)) {
      const clause =
        line.slice(0, at).split(/[;:]|because|\.(?:\s|$)/).pop() ?? "";
      const after = line.slice(at + mark.length);
      const failurePart = after.split(/\b(?:but|however)\b/i)[0];
      const currentEnvironment = /in (?:this|the) environment/i.test(
        clause + failurePart,
      );
      const qualifierClause =
        /\b(?:but|however)\b([^.;]*)/i.exec(after)?.[1] ?? "";
      const otherEnvironment =
        /\b(?:under|on|with|in)\b\s+(?!(?:this|the current|the same)\b)[^.;]*\b(?:python|version|platform|environment)\b/i.test(
          qualifierClause,
        );
      const qualified =
        qualifiesAfter(after) && !(currentEnvironment && otherEnvironment);
      if (!NEGATED_REFERENCE.test(clause) && !qualified) return true;
    }
    return false;
  };
  return graderLines.some((line) =>
    REFERENCE_FAILURE_MARKS.some((mark) => hasUnqualifiedMark(line, mark)),
  )
    ? REFERENCE_FAILURE_MEANING
    : null;
}
