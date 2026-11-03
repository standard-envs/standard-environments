import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";
import { trialDetail } from "@/data/trial.test-support";

import { LiveEventsProvider } from "@/lib/live-events";
import { emitChange, installFakeEventSource, streamSubjects } from "@/lib/live-events.test-support";

import { TrialRunAnalyze } from "./trial-review";

const TRIAL = "47601005-1236-4425-9c77-c713e1f56d09";
const RUN_JOB = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";

/** Provide the shared detail read before resolving the trial association. */
beforeEach(() => {
  vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(TRIAL, { job_id: RUN_JOB }));
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

/** The run as `GET /jobs/{id}` returns it to its submitter, at *status*. */
function run(status: api.PlatformJob["status"]): api.PlatformJob {
  return { id: RUN_JOB, status, submittedBy: "dev-admin" } as api.PlatformJob;
}

/** Render the trial page's GE analyze for a trial in run `RUN_JOB`, inside a fake live stream. */
function renderControl() {
  installFakeEventSource();
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={queries}>
      <LiveEventsProvider>
        <TrialRunAnalyze trialId={TRIAL} devUserId="dev-admin" />
      </LiveEventsProvider>
    </QueryClientProvider>,
  );
}

it("GE analyze on a trial's page analyzes the run that trial belongs to", async () => {
  const user = userEvent.setup();
  vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB });
  vi.spyOn(api, "fetchJob").mockResolvedValue(run("succeeded"));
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

it.each(["pending", "running"] as const)(
  "offers no GE analyze while the trial's run is %s, since its report could not be filed",
  async (status) => {
    vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB });
    const job = vi.spyOn(api, "fetchJob").mockResolvedValue(run(status));
    const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions");
    renderControl();

    await vi.waitFor(() => expect(job).toHaveBeenCalledWith(RUN_JOB));
    expect(screen.queryByRole("button", { name: "GE analyze" })).toBeNull();
    expect(options).not.toHaveBeenCalled();
  },
);

it("offers no GE analyze on a run the viewer cannot read, as the analysis would not find it", async () => {
  vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB });
  // GET /jobs/{id} answers 404 to anyone but the run's submitter or an admin.
  const job = vi.spyOn(api, "fetchJob").mockRejectedValue(new Error(`no job ${RUN_JOB}`));
  const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions");
  renderControl();

  await vi.waitFor(() => expect(job).toHaveBeenCalledWith(RUN_JOB));
  expect(screen.queryByRole("button", { name: "GE analyze" })).toBeNull();
  expect(options).not.toHaveBeenCalled();
});

it("keeps re-reading a live run on its changes through a failed read, and offers GE analyze once it ends", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB });
    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
      plugin: "run-analysis",
      version: "0.3.0",
      targets: ["round", "run_group", "jobs"],
      refusal: null,
    });
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    const job = vi
      .spyOn(api, "fetchJob")
      .mockResolvedValueOnce(run("running"))
      .mockRejectedValueOnce(new Error("network blip"))
      .mockResolvedValue(run("succeeded"));
    renderControl();

    await vi.waitFor(() => expect(job).toHaveBeenCalledTimes(1));
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(job).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual([`job:${RUN_JOB}`]);
    await act(async () => { emitChange([`job:${RUN_JOB}`]); });
    await vi.waitFor(() => expect(job).toHaveBeenCalledTimes(2));
    await act(async () => { emitChange([`job:${RUN_JOB}`]); });

    expect(await screen.findByRole("button", { name: "GE analyze" })).toBeVisible();
    expect(job).toHaveBeenCalledTimes(3);
    expect(streamSubjects()).toEqual([]);
  } finally {
    vi.useRealTimers();
  }
});
