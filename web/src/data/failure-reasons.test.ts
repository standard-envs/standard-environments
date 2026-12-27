import { describe, expect, it } from "vitest";

import {
  failureReasonSentence,
  knownFailureSentence,
  referenceFailureMeaning,
  REFERENCE_FAILURE_MEANING,
} from "./failure-reasons";

describe("failure-reasons", () => {
  /** A known reason code maps to its registry sentence. */
it("reads a stored reason code as its sentence", () => {
    expect(failureReasonSentence("verifier_not_scored")).toBe(
      "The verifier did not score the run.",
    );
  });

  /** Without its registry row, this code would read as the unrecognized reason below. */
it("names an agent phase whose files could not be copied off its machine", () => {
    expect(failureReasonSentence("artifact_collection_failed")).toBe(
      "The agent finished, but its files could not be copied off its machine, so no grader could score them.",
    );
  });

  /** Without its registry row, a failed team checkout would read as unrecognized. */
it("names a team run whose repository could not be checked out before grading", () => {
    expect(failureReasonSentence("verify_checkout_failed")).toBe(
      "The team repository could not be checked out before grading, so the verifier could not score the team's work.",
    );
  });

  /** Without its registry row, agent_no_model_calls would read as unrecognized or null. */
it("explains agent_no_model_calls without claiming why or changing rate_limit", () => {
    expect(failureReasonSentence("agent_no_model_calls")).toBe(
      "No successful model call was recorded.",
    );
    expect(knownFailureSentence("agent_no_model_calls")).toBe(
      "No successful model call was recorded.",
    );
    expect(
      referenceFailureMeaning(
        "429 Too Many Requests",
        "agent",
        "agent_no_model_calls",
      ),
    ).toBeNull();
    expect(failureReasonSentence("rate_limit")).toBe(
      "The model provider rate-limited the run.",
    );
    expect(knownFailureSentence("a_new_code")).toBeNull();
  });

  /** An unknown reason still says the run failed. */
it("still says the run failed for a code the registry does not hold", () => {
    expect(failureReasonSentence("a_new_code")).toBe(
      "The run failed for an unrecognized reason.",
    );
  });

  /** The reference meaning requires the grading phase and a grader line. */
it("names a reference failure only when a grading phase's line does", () => {
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: the reference fails here too",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: the reference failed here too",
        "grader",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "the reference fails here too",
        "agent",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "judge credential refused",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "the reference fails here too",
        "verifier",
        "agent_execution",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "The report says 'the reference failed', but it actually passes",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: judge timed out. The report says 'the reference failed', but it passes",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "The report quotes 'the reference failed'; parser ERROR was unrelated",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: cannot verify the attempt because the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "RewardFileNotFoundError: parser rejected 'HARD FAIL: the reference solution failed'",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: couldn't confirm the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: was unable to verify that the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed. However, the agent's solution passes.",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it never succeeds on a retry",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but rarely; however it passes now",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it never failed before and the reference passes now",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it does not fail anymore",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed in this environment, but it works with the default environment",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it passes none of the tests",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it passes no tests",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it no longer passes",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it never failed before",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it didn't fail this time",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed in this environment, but it passes in Python 3.11",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it is not what succeeds",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it isn't what succeeds",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, but it never actually passes on retries",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed previously, but it passes now and never times out",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed previously, but it passes now; the reference solution failed again",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed in this environment",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed in the environment, but it passes now",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed in this environment",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed in this environment, but it passes now",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed previously, but it passes in this environment",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed in this environment, but it passes under Python 3.11",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed previously, but it passes now",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: could not confirm from the available verifier output that the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: could not confirm the cause; the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] HARD FAIL: the reference solution failed, so the grader cannot verify any attempt",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: could not confirm that the reference fails",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "Failure: NOT SCORED: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "ERROR: HARD FAIL: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "step tests:unit: RewardFileNotFoundError: HARD FAIL: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "step unit tests: [grade] NOT SCORED: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "CRITICAL: HARD FAIL: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "note: HARD FAIL: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "step tests:unit: RuntimeError: parser output: HARD FAIL: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "step tests:unit: RuntimeError: the reference failed previously, but this failure is caused by the agent",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "RuntimeError: parser output contained HARD FAIL: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "[grade] NOT SCORED: parser error while reading `the reference solution failed`",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "HARD FAIL: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "ERROR: the reference failed previously, but this failure is caused by the agent",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(
        "ERROR: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBeNull();
    expect(
      referenceFailureMeaning(null, "verifier", "verifier_not_scored"),
    ).toBeNull();
  });

  /** Inherited object keys are not reason sentences. */
it("does not read an inherited object key as a reason's sentence", () => {
    expect(failureReasonSentence("__proto__")).toBe(
      "The run failed for an unrecognized reason.",
    );
    expect(failureReasonSentence("constructor")).toBe(
      "The run failed for an unrecognized reason.",
    );
  });
});
