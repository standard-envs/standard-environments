import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { IdentityProvider } from "@/lib/identity";

import { BenchTrial } from "./bench-trial";

vi.mock("@/data/real", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/data/real")>()),
  getTrialEntry: () => ({
    id: "trial-a",
    trialName: "trial-a",
    taskName: "acme/widget",
    taskChecksum: "legacy-a",
    taskId: null,
    taskDigest: "sha256:" + "a".repeat(64),
    jobName: "job-a",
    agent: "nop",
    agentVersion: null,
    model: null,
    schemaVersion: "ATIF-v1.7",
    stepCount: 0,
    toolCallCount: 0,
    startedAt: null,
    finishedAt: null,
    exceptionType: null,
    reward: null,
    dimensions: {},
    costUsd: null,
    bytes: 0,
    sha256: "abc",
  }),
  fetchTrialRecord: () => new Promise(() => {}),
}));

// Principal, 2026-11-12: a narrow one-line page header scrolled its contents out of
// view; the bench header wraps as the task and draft headers do.
it("wraps the header onto more rows instead of scrolling it sideways", () => {
  render(
    <IdentityProvider initialIdentity={{ userId: "viewer", displayName: "Viewer", role: "contributor", canReview: false }}>
      <QueryClientProvider client={new QueryClient()}>
        <BenchTrial trialId="trial-a" />
      </QueryClientProvider>
    </IdentityProvider>,
  );

  const header = screen.getByText("acme/widget").closest(".workspace-header");
  expect(header).toHaveClass("flex-wrap", "min-h-[45px]");
  expect(header).not.toHaveClass("h-[45px]", "overflow-x-auto");
});
