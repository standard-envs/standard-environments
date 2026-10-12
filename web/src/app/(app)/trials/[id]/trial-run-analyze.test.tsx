import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";

import { TrialRunAnalyze } from "./trial-review";

const TRIAL = "47601005-1236-4425-9c77-c713e1f56d09";
const RUN_JOB = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";

afterEach(() => {
  vi.restoreAllMocks();
});

it("GE analyze on a trial's page analyzes the run that trial belongs to", async () => {
  const user = userEvent.setup();
  vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB });
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "run_group", "jobs"],
    refusal: null,
  });
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockRejectedValue(new Error("stop"));
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={queries}>
      <TrialRunAnalyze trialId={TRIAL} devUserId="dev-admin" />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: "GE analyze" }));

  expect(launch).toHaveBeenCalledWith({ kind: "jobs", jobIds: [RUN_JOB] });
});

it("offers no GE analyze for a trial with no recorded run", async () => {
  vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: null });
  const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions");
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={queries}>
      <TrialRunAnalyze trialId={TRIAL} devUserId="dev-admin" />
    </QueryClientProvider>,
  );

  await vi.waitFor(() => expect(api.fetchTrialLinks).toHaveBeenCalled());
  expect(screen.queryByRole("button", { name: "GE analyze" })).toBeNull();
  expect(options).not.toHaveBeenCalled();
});
