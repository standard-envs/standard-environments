import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import * as api from "@/data/client";
import type { PlatformJob } from "@/data/client";
import { ExactRunPending } from "./workbench";

afterEach(() => vi.restoreAllMocks());

const JOB: PlatformJob = {
  id: "a3dea0fe-faf7-4b8b-8177-39af89d19065",
  submittedAt: "2026-09-28T16:47:26Z",
  kind: "harbor_run",
  status: "running",
  stage: "acquiring_capacity",
  environment: "gcpbatch",
  cancelRequestedAt: null,
  estimatedUsd: 1.5,
  trialIds: [],
  liveTrialIds: [],
};

it("shows the sandbox stage the runs list shows, not only the status", () => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([]);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ExactRunPending jobId={JOB.id} job={JOB} loading={false} error={null} />
    </QueryClientProvider>,
  );

  expect(screen.getByText("acquiring_capacity")).toBeInTheDocument();
  expect(screen.queryByText("running")).not.toBeInTheDocument();
});

it("keeps the runs list's status tone for a job with no stage", () => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([]);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ExactRunPending
        jobId={JOB.id}
        job={{ ...JOB, status: "failed", stage: null }}
        loading={false}
        error={null}
      />
    </QueryClientProvider>,
  );

  expect(screen.getByText("failed")).toHaveClass("text-err");
});
