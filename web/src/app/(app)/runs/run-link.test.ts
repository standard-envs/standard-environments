import { describe, expect, it } from "vitest";

import type { Run } from "@/data/runs-client";

import { isOwnRun, runDestination, runLogsDestination } from "./run-link";

const VIEWER = "dev-contributor";
const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const TRIAL_ID = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";

function run(overrides: Partial<Run> = {}): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId: TASK_ID,
    taskName: "world131-ib-05",
    taskVersion: null,
    org: "apex-agents",
    dataset: "apex-agents/apex-agents",
    agent: "codex",
    model: "gpt-5.4",
    status: "succeeded",
    cancelRequestedAt: null,
    reward: 1,
    costUsd: 0.36,
    lastError: null,
    failureStage: null,
    failureReason: null,
    failureRetryable: null,
    retryOfJobId: null,
    retryOfTrialId: null,
    replacedByJobId: null,
    replacedByJobStatus: null,
    submittedAt: "2026-08-27T02:15:00Z",
    startedAt: "2026-08-27T02:15:04Z",
    finishedAt: "2026-08-27T02:17:41Z",
    submittedBy: VIEWER,
    trialIds: [TRIAL_ID],
    ...overrides,
  };
}

describe("runDestination", () => {
  it("sends an own live run back to its workbench, not to a half-written trial", () => {
    // The exact job identity is required because grouped executions are not
    // part of the task-level `/jobs/active` uniqueness contract.
    expect(runDestination(run({ status: "running" }), VIEWER)).toEqual(
      { taskId: TASK_ID, jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10" },
    );
    expect(runDestination(run({ status: "pending" }), VIEWER)).toEqual(
      { taskId: TASK_ID, jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10" },
    );
  });

  it("opens the ingested trial for a finished run", () => {
    expect(runDestination(run(), VIEWER)).toBe(`/trials/${TRIAL_ID}`);
  });

  it("opens a regraded import's own trial, which its run no longer lists", () => {
    const imported = {
      trialId: TRIAL_ID, sourceTrialId: null, label: null, executed: null, earned: 3, available: 5, usageUsd: null, unpriced: null, comparison: null,
    };
    expect(runDestination(run({ trialIds: [], imported }), VIEWER)).toBe(`/trials/${TRIAL_ID}`);
  });

  /**
   * A stranger's row only reaches this client when the server's predicate
   * served it, which is when the task is public. Given such a row, the
   * finished trial is readable — the client does not second-guess it.
   */
  it("opens a stranger's finished run on a public task", () => {
    expect(runDestination(run({ submittedBy: "someone-else" }), VIEWER)).toBe(
      `/trials/${TRIAL_ID}`,
    );
  });

  /* An ingested trial outranks the activity-row rule even mid-run: the
     record is already public-task readable (Devin, PR 102). */
  it("opens a stranger's already-ingested trial while the run is still active", () => {
    expect(
      runDestination(run({ submittedBy: "someone-else", status: "running" }), VIEWER),
    ).toBe(`/trials/${TRIAL_ID}`);
  });

  /**
   * The stream authorizes submitter-or-admin, so a link on someone else's
   * running job could only ever 403. The row is an activity row instead:
   * visible, not readable.
   */
  it("leaves a stranger's running run unlinked", () => {
    expect(
      runDestination(
        run({ submittedBy: "someone-else", status: "running", trialIds: [] }),
        VIEWER,
      ),
    ).toBeNull();
  });

  it("still re-enters an own errored run, which is the row that has to be re-enterable", () => {
    expect(
      runDestination(
        run({ status: "failed", trialIds: [], lastError: "boom" }),
        VIEWER,
      ),
    ).toEqual(
      { taskId: TASK_ID, jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10" },
    );
  });

  it("goes nowhere rather than to a broken route when the task is unknown", () => {
    expect(runDestination(run({ taskId: null, trialIds: [] }), VIEWER)).toBeNull();
  });

  it("never treats an unattributed run as the viewer's own", () => {
    expect(isOwnRun(run({ submittedBy: null }), VIEWER)).toBe(false);
    expect(
      runDestination(run({ submittedBy: null, status: "running", trialIds: [] }), VIEWER),
    ).toBeNull();
  });
});

it("keeps successful run logs reachable only for their owner", () => {
  expect(runLogsDestination(run(), VIEWER)).toEqual({ taskId: TASK_ID, jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10" });
  expect(runLogsDestination(run({ submittedBy: "other" }), VIEWER)).toBeNull();
  expect(runLogsDestination(run({ submittedBy: null }), VIEWER)).toBeNull();
  expect(runLogsDestination(run({ taskId: null }), VIEWER)).toBeNull();
});
