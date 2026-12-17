import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { AccessReset } from "@/data/access-reset";
import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";
import * as hooks from "@/data/hooks";
import { trialDetail } from "@/data/trial.test-support";
import * as identityStore from "@/lib/identity-store";
import { useIdentity } from "@/lib/identity";
import { createQueryClient } from "@/lib/query-client";
import { ViewerQueryClient } from "@/lib/viewer-cache";

import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import { TrialRunAnalyze } from "./trial-review";

const listState = vi.hoisted(() => ({ movedTo: undefined as number | undefined }));
vi.mock("@/lib/zero-reads", async (original) => ({
  ...await original<typeof import("@/lib/zero-reads")>(),
  useZeroListChange: () => listState.movedTo,
}));

const TRIAL = "47601005-1236-4425-9c77-c713e1f56d09";
const RUN_JOB = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const ANALYSIS_ID = "9fc337d2-7797-4fac-8813-ff46a31aa0ed";

/** Provide the shared detail read before resolving the trial association. */
beforeEach(() => {
  listState.movedTo = undefined;
  identityStore.setIdentity(identityStore.PRESETS.admin);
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

/** Render the trial page's SE analyze for a trial in run `RUN_JOB`, inside a fake live stream. */
function renderControl() {
  installFakeEventSource();
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <LiveQueryProvider client={queries}>
      
        <TrialRunAnalyze trialId={TRIAL} devUserId="dev-admin" />
      
    </LiveQueryProvider>,
  );
}

it("SE analyze on a trial's page analyzes the run that trial belongs to", async () => {
  const user = userEvent.setup();
  vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB, readableJobId: RUN_JOB });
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

  await user.click(await screen.findByRole("button", { name: "SE analyze" }));

  expect(launch).toHaveBeenCalledWith({ kind: "jobs", jobIds: [RUN_JOB] });
});

it("offers no SE analyze for a trial with no recorded run", async () => {
  vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: null, readableJobId: null });
  const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions");
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={queries}>
      <TrialRunAnalyze trialId={TRIAL} devUserId="dev-admin" />
    </QueryClientProvider>,
  );

  await vi.waitFor(() => expect(api.fetchTrialLinks).toHaveBeenCalled());
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  expect(options).not.toHaveBeenCalled();
});

it.each(["pending", "running"] as const)(
  "offers no SE analyze while the trial's run is %s, since its report could not be filed",
  async (status) => {
    vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB, readableJobId: RUN_JOB });
    const job = vi.spyOn(api, "fetchJob").mockResolvedValue(run(status));
    const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions");
    renderControl();

    await vi.waitFor(() => expect(job).toHaveBeenCalledWith(RUN_JOB));
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
    expect(options).not.toHaveBeenCalled();
  },
);

it("offers no SE analyze on a run the viewer cannot read, as the analysis would not find it", async () => {
  vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB, readableJobId: RUN_JOB });
  // GET /jobs/{id} answers 404 to anyone but the run's submitter or an admin.
  const job = vi.spyOn(api, "fetchJob").mockRejectedValue(new Error(`no job ${RUN_JOB}`));
  const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions");
  renderControl();

  await vi.waitFor(() => expect(job).toHaveBeenCalledWith(RUN_JOB));
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  expect(options).not.toHaveBeenCalled();
});

it("keeps re-reading a live run on its changes through a failed read, and offers SE analyze once it ends", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({ taskId: null, jobId: RUN_JOB, readableJobId: RUN_JOB });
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

    expect(await screen.findByRole("button", { name: "SE analyze" })).toBeVisible();
    expect(job).toHaveBeenCalledTimes(3);
    expect(streamSubjects()).toEqual([]);
  } finally {
    vi.useRealTimers();
  }
});

/** Schema-valid ready analysis report targeting `RUN_JOB`. */
function readyReport(): analysesApi.Analysis {
  return {
    analysisId: ANALYSIS_ID,
    targetKind: "jobs",
    roundId: null,
    roundRevision: null,
    currentRevision: null,
    stale: false,
    groupId: null,
    jobIds: [RUN_JOB],
    trialIds: [],
    status: "ready",
    agent: "codex",
    error: null,
    canCancel: false,
    canDelete: false,
    tokens: null,
    fileCount: 1,
    producer: "run-analysis@0.3.0",
    model: "gpt-6",
    author: "Dev Admin",
    createdAt: "2026-12-01T12:05:00Z",
  };
}

/** Launch options allowing SE analyze when launchable. */
const READY_LAUNCH_OPTIONS: analysesApi.AnalysisLaunchOptions = {
  plugin: "run-analysis",
  version: "0.3.0",
  targets: ["round", "run_group", "jobs"],
  refusal: null,
};

it.each([null, undefined])(
  "skips GET /jobs/{id} under production createQueryClient when readable_job_id is %s",
  async (readableJobId) => {
    identityStore.setIdentity(identityStore.PRESETS.contributor);
    const detail = trialDetail(TRIAL, {
      job_id: RUN_JOB,
      ...(readableJobId !== undefined ? { readable_job_id: readableJobId } : {}),
    } as Record<string, unknown>);
    vi.mocked(api.fetchApiTrial).mockResolvedValue(detail);
    const job = vi.spyOn(api, "fetchJob").mockRejectedValue(new api.ApiRequestError(`no job ${RUN_JOB}`, 404));
    const analyses = vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(READY_LAUNCH_OPTIONS);
    const client = createQueryClient();

    render(
      <QueryClientProvider client={client}>
        <TrialRunAnalyze trialId={TRIAL} devUserId={identityStore.PRESETS.contributor.userId} />
      </QueryClientProvider>,
    );

    await vi.waitFor(() => {
      expect(client.getQueryState(hooks.queryKeys.trialTask(TRIAL, identityStore.PRESETS.contributor.userId))?.status).toBe("success");
    });
    expect(job).not.toHaveBeenCalled();
    expect(analyses).not.toHaveBeenCalled();
    expect(options).not.toHaveBeenCalled();
    expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  },
);

it.each([
  ["owner", "contributor", "dev-contributor", true],
  ["admin", "admin", "someone-else", true],
  ["authorized shared reader", "contributor", "someone-else", false],
] as const)(
  "renders real AnalyzeControl report and launch gating for %s with production createQueryClient",
  async (_label, role, submittedBy, canLaunch) => {
    identityStore.setIdentity(identityStore.PRESETS[role]);
    vi.mocked(api.fetchApiTrial).mockResolvedValue(
      trialDetail(TRIAL, { job_id: RUN_JOB, readable_job_id: RUN_JOB } as Record<string, unknown>),
    );
    const job = vi.spyOn(api, "fetchJob").mockResolvedValue({ id: RUN_JOB, status: "succeeded", submittedBy } as api.PlatformJob);
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([readyReport()]);
    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(READY_LAUNCH_OPTIONS);
    const client = createQueryClient();

    render(
      <QueryClientProvider client={client}>
        <TrialRunAnalyze trialId={TRIAL} devUserId={identityStore.PRESETS[role].userId} />
      </QueryClientProvider>,
    );

    const link = await screen.findByRole("link", { name: "View analysis" });
    expect(link).toHaveAttribute("href", `/benchmarks/analyses/${ANALYSIS_ID}`);
    expect(job).toHaveBeenCalledTimes(1);
    if (canLaunch) {
      expect(await screen.findByRole("button", { name: "SE analyze" })).toBeVisible();
    } else {
      await act(async () => {});
      expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
    }
  },
);

it("recovers shared reports on access gain and retires hot job cache on withdrawal via AccessReset", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    identityStore.setIdentity(identityStore.PRESETS.contributor);
    const viewer = identityStore.PRESETS.contributor.userId;
    vi.mocked(api.fetchApiTrial).mockResolvedValue(
      trialDetail(TRIAL, { job_id: RUN_JOB, readable_job_id: null } as Record<string, unknown>),
    );
    const job = vi.spyOn(api, "fetchJob").mockResolvedValue({
      id: RUN_JOB, status: "succeeded", submittedBy: "someone-else",
    } as api.PlatformJob);
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([readyReport()]);
    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(READY_LAUNCH_OPTIONS);
    const client = createQueryClient();
    const shell = () => (
      <QueryClientProvider client={client}>
        <AccessReset />
        <TrialRunAnalyze trialId={TRIAL} devUserId={viewer} />
      </QueryClientProvider>
    );

    const view = render(shell());
    await vi.waitFor(() => {
      expect(client.getQueryState(hooks.queryKeys.trialTask(TRIAL, viewer))?.status).toBe("success");
    });
    expect(job).not.toHaveBeenCalled();
    expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();

    // Grant gain: AccessReset invalidates trial detail, readable_job_id unlocks shared report.
    vi.mocked(api.fetchApiTrial).mockResolvedValue(
      trialDetail(TRIAL, { job_id: RUN_JOB, readable_job_id: RUN_JOB } as Record<string, unknown>),
    );
    await act(async () => {
      listState.movedTo = 1;
      view.rerender(shell());
    });
    expect(await screen.findByRole("link", { name: "View analysis" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
    expect(client.getQueryState(hooks.queryKeys.job(RUN_JOB, viewer))?.data).toBeDefined();

    // Grant withdrawal: server denies job (404) and returns readable_job_id: null on still-readable trial.
    vi.mocked(api.fetchApiTrial).mockResolvedValue(
      trialDetail(TRIAL, { job_id: RUN_JOB, readable_job_id: null } as Record<string, unknown>),
    );
    job.mockRejectedValue(new api.ApiRequestError(`no job ${RUN_JOB}`, 404));
    await act(async () => {
      listState.movedTo = 2;
      view.rerender(shell());
      await vi.advanceTimersByTimeAsync(1_500);
    });
    await vi.waitFor(() => {
      expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();
      expect(client.getQueryState(hooks.queryKeys.job(RUN_JOB, viewer))?.data).toBeUndefined();
    });

    // Subsequent remount on the same hot client makes 0 speculative fetchJob calls.
    const callsAtWithdrawal = job.mock.calls.length;
    view.unmount();
    render(shell());
    await vi.waitFor(() => {
      expect(client.getQueryState(hooks.queryKeys.trialTask(TRIAL, viewer))?.status).toBe("success");
    });
    expect(job).toHaveBeenCalledTimes(callsAtWithdrawal);
    expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("drops hot cached job data on prior success followed by job-detail 404 denial", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    identityStore.setIdentity(identityStore.PRESETS.contributor);
    const viewer = identityStore.PRESETS.contributor.userId;
    vi.mocked(api.fetchApiTrial).mockResolvedValue(
      trialDetail(TRIAL, { job_id: RUN_JOB, readable_job_id: RUN_JOB } as Record<string, unknown>),
    );
    const job = vi.spyOn(api, "fetchJob").mockResolvedValueOnce({
      id: RUN_JOB, status: "succeeded", submittedBy: "someone-else",
    } as api.PlatformJob);
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([readyReport()]);
    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(READY_LAUNCH_OPTIONS);
    const client = createQueryClient();

    render(
      <QueryClientProvider client={client}>
        <TrialRunAnalyze trialId={TRIAL} devUserId={viewer} />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("link", { name: "View analysis" })).toBeVisible();

    job.mockRejectedValue(new api.ApiRequestError(`no job ${RUN_JOB}`, 404));
    await act(async () => {
      void client.invalidateQueries({ queryKey: hooks.queryKeys.job(RUN_JOB, viewer), exact: true });
      await vi.advanceTimersByTimeAsync(1_500);
    });
    await vi.waitFor(() => {
      const state = client.getQueryState(hooks.queryKeys.job(RUN_JOB, viewer));
      expect(state?.status).toBe("error");
      expect(state?.data).toBeUndefined();
      expect(state?.dataUpdatedAt).toBe(0);
    });
    expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("keeps shared report live transition from running to terminal without exposing launch", async () => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  const viewer = identityStore.PRESETS.contributor.userId;
  vi.mocked(api.fetchApiTrial).mockResolvedValue(
    trialDetail(TRIAL, { job_id: RUN_JOB, readable_job_id: RUN_JOB } as Record<string, unknown>),
  );
  const job = vi
    .spyOn(api, "fetchJob")
    .mockResolvedValueOnce({ id: RUN_JOB, status: "running", submittedBy: "someone-else" } as api.PlatformJob)
    .mockResolvedValueOnce({ id: RUN_JOB, status: "succeeded", submittedBy: "someone-else" } as api.PlatformJob);
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([readyReport()]);
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(READY_LAUNCH_OPTIONS);
  const client = createQueryClient();

  render(
    <LiveQueryProvider client={client}>
      <TrialRunAnalyze trialId={TRIAL} devUserId={viewer} />
    </LiveQueryProvider>,
  );

  await vi.waitFor(() => expect(streamSubjects()).toEqual([`job:${RUN_JOB}`]));
  expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();

  await act(async () => {
    emitChange([`job:${RUN_JOB}`]);
  });

  expect(await screen.findByRole("link", { name: "View analysis" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  expect(job).toHaveBeenCalledTimes(2);
});

it("isolates hot job cache across viewer switches in ViewerQueryClient without speculative 404s", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  vi.mocked(api.fetchApiTrial).mockResolvedValue(
    trialDetail(TRIAL, { job_id: RUN_JOB, readable_job_id: RUN_JOB } as Record<string, unknown>),
  );
  const job = vi.spyOn(api, "fetchJob").mockResolvedValue({
    id: RUN_JOB, status: "succeeded", submittedBy: "someone-else",
  } as api.PlatformJob);
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([readyReport()]);
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(READY_LAUNCH_OPTIONS);

  /** Render TrialRunAnalyze for the active viewer identity. */
  const Shell = () => {
    const { identity } = useIdentity();
    return <TrialRunAnalyze trialId={TRIAL} devUserId={identity.userId} />;
  };
  const view = render(<ViewerQueryClient><Shell /></ViewerQueryClient>);
  expect(await screen.findByRole("link", { name: "View analysis" })).toBeVisible();
  expect(await screen.findByRole("button", { name: "SE analyze" })).toBeVisible();
  expect(job).toHaveBeenCalledTimes(1);

  vi.mocked(api.fetchApiTrial).mockResolvedValue(
    trialDetail(TRIAL, { job_id: RUN_JOB, readable_job_id: null } as Record<string, unknown>),
  );
  await act(async () => {
    identityStore.setIdentity(identityStore.PRESETS.contributor);
  });
  await vi.waitFor(() => {
    expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  });
  expect(job).toHaveBeenCalledTimes(1);
  view.unmount();
});
