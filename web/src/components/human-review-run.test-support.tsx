import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";

import type { Run } from "@/data/runs-client";

import { RunDeleteMenu } from "./run-delete";

export const GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
export const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
export const JOB = "5a1c3e7f-9b2d-4f6a-8c0e-1d3b5f7a9c2e";

/** A finished run of the reviewed task as the runs API returns it, with *overrides* applied. */
export function reviewedRun(overrides: Partial<Run> = {}): Run {
  return {
    jobId: JOB, taskId: TASK, taskName: "Article", taskVersion: 1, org: "prose", dataset: "prose/articles",
    agent: "codex", model: "gpt-5.4", status: "succeeded", cancelRequestedAt: null, reward: 0.8, costUsd: 0.36,
    lastError: null, failureStage: null, failureReason: null, failureRetryable: null, retryOfJobId: null,
    retryOfTrialId: null, replacedByJobId: null, replacedByJobStatus: null, submittedAt: "2026-11-02T14:00:00Z",
    startedAt: "2026-11-02T14:00:04Z", finishedAt: "2026-11-02T14:02:41Z", submittedBy: "another-owner",
    trialIds: ["9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f"],
    ...overrides,
  };
}

/** Render a run row's menu over *client*. */
export function renderRunMenu(client: QueryClient, run: Run = reviewedRun()) {
  return render(<QueryClientProvider client={client}><RunDeleteMenu run={run} /></QueryClientProvider>);
}

/** Render a run row's menu and pick its review entry, as a reviewer does. */
export async function pickRunReview(client: QueryClient, run: Run = reviewedRun()) {
  renderRunMenu(client, run);
  fireEvent.click(screen.getByRole("button", { name: `Actions for run ${run.jobId.slice(0, 8)}` }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Review task outputs" }));
}
