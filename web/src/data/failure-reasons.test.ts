import { describe, expect, it } from "vitest";

import {
  failureReasonSentence,
  referenceFailureMeaning,
  REFERENCE_FAILURE_MEANING,
} from "./failure-reasons";

describe("failure-reasons", () => {
  it("reads a stored reason code as its sentence", () => {
    expect(failureReasonSentence("verifier_not_scored")).toBe(
      "The verifier did not score the run.",
    );
  });

  it("still says the run failed for a code the registry does not hold", () => {
    expect(failureReasonSentence("a_new_code")).toBe(
      "The run failed for an unrecognized reason.",
    );
  });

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
        "step tests:unit: RewardFileNotFoundError: HARD FAIL: the reference solution failed",
        "verifier",
        "verifier_not_scored",
      ),
    ).toBe(REFERENCE_FAILURE_MEANING);
    expect(
      referenceFailureMeaning(
        "step tests:unit: RuntimeError: the reference failed previously, but this failure is caused by the agent",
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

  it("does not read an inherited object key as a reason's sentence", () => {
    expect(failureReasonSentence("__proto__")).toBe(
      "The run failed for an unrecognized reason.",
    );
    expect(failureReasonSentence("constructor")).toBe(
      "The run failed for an unrecognized reason.",
    );
  });
});
