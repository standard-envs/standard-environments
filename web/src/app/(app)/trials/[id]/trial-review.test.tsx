import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { Credential, Transcript } from "@/contracts";
import * as api from "@/data/client";
import type { JudgeSourceCatalog } from "@/data/client";
import { JUDGE_SOURCE_LEVELS } from "@/data/judge-source-levels.fixture";
import { fetchTrialTraces, retryTrialGrading, type TrialTrace } from "@/data/trial-stream";

import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";
import { appears, outsideAct } from "@/test/events";
import type { ModuleCapabilities } from "@/modules/types";

import {
  shouldOfferAgentPhaseFolder,
  shouldOfferRunFolder,
  shouldOfferTrialAnalysis,
  Traces,
  TrialAnalysisControl,
  TrialGradingRetryControl,
} from "./trial-review";

const { push } = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", async (original) => ({
  ...await original<typeof import("next/navigation")>(),
  useRouter: () => ({ push }),
}));

const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const TRIAL_DETAIL = {
  trial_id: TRIAL,
  task_id: null,
  agent_name: "codex",
  model_name: "gpt-5.4",
  exception_type: null,
  started_at: "2026-08-27T10:00:00Z",
  finished_at: "2026-08-27T10:01:00Z",
  cost_usd: null,
};
const CAPS: ModuleCapabilities = {
  canWrite: false,
  canReview: false,
  isAdmin: false, isOwner: false,
};
const BASE_TRANSCRIPT: Transcript = {
  trialId: TRIAL,
  agent: "codex",
  model: "gpt-5.4",
  modelProvider: "openai",
  credentialSource: "byo_api_key",
  judge: null,
  status: "complete",
  startedAt: "2026-08-27T10:00:00Z",
  durationMs: 1000,
  costUsd: null,
  costMeasurementSource: null,
  tokens: { input: null, cache: null, output: null },
  steps: [],
};
const ROW: TrialTrace = {
  name: "agent/trajectory.json",
  kind: "agent-trajectory",
  mediaType: "application/json",
  sizeBytes: 512,
  modifiedAt: "2026-08-27T10:00:00Z",
  truncated: false,
};

const initialUrl = window.location.href;
const initialHistoryState = window.history.state;

afterEach(() => {
  push.mockReset();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  window.history.replaceState(initialHistoryState, "", initialUrl);
});

it("offers the run folder only to a viewer the trial is not redacted for", () => {
  expect(shouldOfferRunFolder(true, { ...BASE_TRANSCRIPT, canAnalyze: true })).toBe(true);
  expect(shouldOfferRunFolder(true, { ...BASE_TRANSCRIPT, canAnalyze: false })).toBe(false);
  expect(shouldOfferRunFolder(true, undefined)).toBe(false);
  expect(shouldOfferRunFolder(false, BASE_TRANSCRIPT)).toBe(false);
});

it("offers the agent phase folder only for a regraded trial the viewer can open (#2281)", () => {
  const regraded = { ...BASE_TRANSCRIPT, canAnalyze: true, agentPhaseFolder: true };
  expect(shouldOfferAgentPhaseFolder(true, regraded)).toBe(true);
  expect(shouldOfferAgentPhaseFolder(true, { ...regraded, agentPhaseFolder: false })).toBe(false);
  expect(shouldOfferAgentPhaseFolder(true, { ...regraded, canAnalyze: false })).toBe(false);
  expect(shouldOfferAgentPhaseFolder(false, regraded)).toBe(false);
});

it("offers Analyze only for an owned completed API trial", () => {
  expect(
    shouldOfferTrialAnalysis(true, { ...BASE_TRANSCRIPT, canAnalyze: true }),
  ).toBe(true);
  expect(
    shouldOfferTrialAnalysis(true, { ...BASE_TRANSCRIPT, canAnalyze: false }),
  ).toBe(false);
  expect(shouldOfferTrialAnalysis(false, BASE_TRANSCRIPT)).toBe(false);
});

it("retries only grading when the server marks retained evidence eligible", async () => {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
    init?.method === "POST"
      ? Response.json({
          job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
          status: "pending",
          retry_of_trial_id: TRIAL,
        })
      : Response.json({
          ...TRIAL_DETAIL,
          grading_retryable: true,
          grading_retry_reason: null,
          grading_retry_job_id: null,
        }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl
        trialId={TRIAL}
        devUserId="dev-contributor"
      />
    </QueryClientProvider>,
  );

  await userEvent.click(
    await screen.findByRole("button", { name: "Retry grading" }),
  );

  expect(fetchMock).toHaveBeenCalledWith(
    expect.stringContaining(`/trials/${TRIAL}/retry-grading`),
    expect.objectContaining({ method: "POST" }),
  );
});

const JUDGE_CREDENTIAL_ID = "f170263d-a7da-4471-9eb4-97d1972ba455";
const JUDGE_SOURCES: readonly JudgeSourceCatalog[] = [
  {
    id: "codex",
    ...JUDGE_SOURCE_LEVELS["codex"],
    state: "live",
    models: [{ slug: "gpt-5.6-sol", efforts: ["low", "ultra"], defaultEffort: "low" }],
    label: "codex — Codex CLI",
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription", "api_key"],
    credentialRequired: true,
  },
];
const JUDGE_CREDENTIAL: Credential = {
  id: JUDGE_CREDENTIAL_ID,
  provider: "openai",
  kind: "oauth_subscription",
  label: "chosen judge",
  fingerprint: `sha256:${JUDGE_CREDENTIAL_ID}`,
  hint: "auth.json",
  credentialSource: "byo_oauth",
  health: "valid",
  usable: true,
  isDefault: false,
  createdAt: "2026-08-31T12:00:00Z",
};

it.each([
  ["Retry grading", "an unavailable Docker result", false],
  ["Regrade with this judge", "an unavailable Docker result", false],
  ["Retry grading", "a failed readiness recheck", true],
  ["Regrade with this judge", "a failed readiness recheck", true],
] as const)(
  "does not POST from %s after %s",
  /** Exercise both grading actions while Docker's old verdict is stale and after it updates. */
  async (submit, _case, recheckFails) => {
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue(JUDGE_SOURCES);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([JUDGE_CREDENTIAL]);
    const docker = {
      provider: "docker", label: "Local Docker", description: "this worker (docker or gke)",
      accepts_drafts: true, sizes_boot_disk: false, ready: true, can_prepare: false, reason: null,
    };
    const freshReadiness = Promise.withResolvers<Response>();
    let recheck = false;
    const fetchMock = vi.fn(/** Keep the recheck pending while recording any grading submission. */ async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") return Response.json({ detail: "unavailable" }, { status: 409 });
      if (String(input).endsWith("/run-groups/readiness")) {
        return recheck ? freshReadiness.promise : Response.json({ lanes: [docker] });
      }
      return Response.json({ ...TRIAL_DETAIL, grading_retryable: true, grading_retry_reason: null, grading_retry_job_id: null });
    });
    /** Isolate grading submissions from initial and recheck reads. */
    const gradingPosts = () => fetchMock.mock.calls.filter(
      /** Keep requests made with POST. */ ([, init]) => init?.method === "POST",
    );
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
      </QueryClientProvider>,
    );
    const lane = await screen.findByRole("combobox", { name: "Lane to grade on" });
    await userEvent.selectOptions(lane, "docker");
    if (submit === "Regrade with this judge") {
      await userEvent.click(screen.getByRole("button", { name: "Change judge" }));
      await screen.findByRole("option", { name: "codex — Codex CLI" });
      await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
      await userEvent.selectOptions(await screen.findByRole("combobox", { name: /^judge model/ }), "gpt-5.6-sol");
    }
    const button = screen.getByRole("button", { name: submit });
    expect(button).toBeEnabled();

    const recheckButton = screen.getByRole("button", { name: "Recheck readiness" });
    try {
      recheck = true;
      await userEvent.click(recheckButton);
      await waitFor(/** Wait until the recheck is in flight. */ () => expect(recheckButton).toBeDisabled());
      expect(screen.getByRole("option", { name: "Local Docker" })).toBeEnabled();

      await userEvent.click(button);
      const posts = gradingPosts();
      expect(posts, `Unexpected grading POSTs during readiness recheck: ${JSON.stringify(posts)}`).toEqual([]);
      expect(button).toBeDisabled();
    } finally {
      freshReadiness.resolve(recheckFails
        ? Response.json({ detail: "Lane readiness check failed" }, { status: 503 })
        : Response.json({ lanes: [{ ...docker, ready: false, reason: "daemon stopped" }] }));
    }
    if (recheckFails) {
      expect(await screen.findByText("Lane readiness check failed")).toBeVisible();
      expect(screen.getByRole("option", { name: "Local Docker" })).toBeEnabled();
    } else {
      await screen.findByRole("option", { name: "Local Docker — unavailable: daemon stopped" });
    }
    expect(button, "Expected the grading action to be disabled after readiness settles").toBeDisabled();
    await userEvent.click(button);
    const posts = gradingPosts();
    expect(posts, `Unexpected grading POSTs: ${JSON.stringify(posts)}`).toEqual([]);
    expect(lane).toHaveValue("docker");
  },
);

it("names a judge failure that will repeat and regrades with a picked judge", async () => {
  // Job fc49424d (2026-09-15): the provider refused the judge model for a
  // ChatGPT-plan Codex credential; retrying as-is fails again, so the control
  // says so and lets the user pick another judge.
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue(JUDGE_SOURCES);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([JUDGE_CREDENTIAL]);
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
    init?.method === "POST"
      ? Response.json({
          job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
          status: "pending",
          retry_of_trial_id: TRIAL,
        })
      : Response.json({
          ...TRIAL_DETAIL,
          grading_retryable: true,
          grading_retry_reason: null,
          grading_retry_job_id: null,
          attempt_failure: {
            phase: "verifier",
            code: "judge_model_unsupported",
            message: "The 'gpt-5.4-mini' model is not supported",
            retryable: false,
          },
        }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByText(/The 'gpt-5.4-mini' model is not supported/),
  ).toBeInTheDocument();
  expect(screen.getByText(/same judge will fail again/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Change judge" }));
  await screen.findByRole("option", { name: "codex — Codex CLI" });
  await userEvent.selectOptions(
    screen.getByRole("combobox", { name: "judge" }),
    "codex",
  );
  await userEvent.selectOptions(
    await screen.findByRole("combobox", { name: /^judge model/ }),
    "gpt-5.6-sol",
  );
  await userEvent.click(
    screen.getByRole("button", { name: "Regrade with this judge" }),
  );

  const post = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
  expect(post?.[0]).toEqual(expect.stringContaining(`/trials/${TRIAL}/retry-grading`));
  expect(JSON.parse(String(post?.[1]?.body))).toEqual({
    judge_credential_id: JUDGE_CREDENTIAL_ID,
    // gpt-5.6-sol lists low and ultra, no medium: the judge starts at its model default.
    env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol", CODEX_MODEL_EFFORT: "low" },
  });
  vi.restoreAllMocks();
});

it("offers credentialless self-hosted judges in the regrade picker (445)", async () => {
  // 445 reverses PR 395 r2: a regrade rebuilds the gateway route for a switched
  // judge, so a self-hosted judge (provider_route, no credential) is a valid pick.
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([
    ...JUDGE_SOURCES,
    {
      id: "self-hosted",
      ...JUDGE_SOURCE_LEVELS["self-hosted"],
      state: "live",
      models: [{ slug: "sh-0123abcd-judge-7b", efforts: [] }],
      label: "self-hosted — your servers",
      credentialProvider: "self_hosted",
      credentialKinds: [],
      credentialRequired: false,
      judgeRoutePrefix: "openai",
    },
  ]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([JUDGE_CREDENTIAL]);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: null,
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  await userEvent.click(
    await screen.findByRole("button", { name: "Change judge" }),
  );
  await screen.findByRole("option", { name: "codex — Codex CLI" });

  expect(
    screen.getByRole("option", { name: "self-hosted — your servers" }),
  ).toBeInTheDocument();
  vi.restoreAllMocks();
});

it("does not offer the same-judge retry when the failure would repeat", async () => {
  // Codex PR 395 r3: a non-retryable verifier failure retried as-is only
  // spends compute on a predictable failure; the judge has to change.
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: null,
        attempt_failure: {
          phase: "verifier",
          code: "judge_credential_unusable",
          message: "401 unauthorized",
          retryable: false,
        },
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByRole("button", { name: "Change judge" }),
  ).toBeEnabled();
  expect(
    screen.queryByRole("button", { name: "Retry grading" }),
  ).not.toBeInTheDocument();
});

it("hides judge switching when the server says the source judge cannot change", async () => {
  // Codex PR 395 r3: a self-hosted source judge grades through a gateway
  // route a regrade only clones; the API reports it as not switchable.
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: null,
        grading_judge_switchable: false,
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeEnabled();
  expect(
    screen.queryByRole("button", { name: "Change judge" }),
  ).not.toBeInTheDocument();
});

it("keeps the self-hosted remediation to one header line", async () => {
  // Codex PR 395 r9: a judge failure on a non-switchable source renders the
  // remediation beside the failure note in the fixed 45px header.
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: null,
        grading_judge_switchable: false,
        attempt_failure: {
          phase: "verifier",
          code: "judge_model_unsupported",
          message: "judge refused",
          retryable: false,
        },
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  const hint = await screen.findByText(/cannot be switched on a regrade/);
  expect(hint).toHaveClass("truncate");
  expect(hint).toHaveAttribute("title", expect.stringMatching(/launch a new run$/));
  expect(screen.queryByRole("button", { name: "Change judge" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry grading" })).not.toBeInTheDocument();
});

const REPLACEMENT_JOB = "26af7554-ad7d-4141-b9bb-d31b12933aa0";
const REPLACEMENT_TASK = "c61c94ce-d236-4d78-a6a0-5c9d6ecb474c";

function jobRow(jobId: string, status: string) {
  return {
    job_id: jobId,
    task_id: REPLACEMENT_TASK,
    navigation_task_id: REPLACEMENT_TASK,
    submitted_at: "2026-09-15T16:00:00+00:00",
    kind: "grading-retry",
    status,
    environment: "docker",
  };
}

it("follows an active replacement to its terminal state on its job's changes, without a remount", async () => {
  // Codex PR 395 r3: refetch-on-focus is off app-wide, so the chip follows the job's events.
  // Codex PR 395 r6: each re-read is the job row, not the whole trial detail.
  vi.useFakeTimers({ shouldAdvanceTime: true });
  installFakeEventSource();
  let jobReads = 0;
  let trialReads = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/jobs/")) {
        jobReads += 1;
        return Response.json(
          jobRow(REPLACEMENT_JOB, jobReads >= 2 ? "succeeded" : "running"),
        );
      }
      // A regradable trial also asks for lane readiness (#1058); that is not a trial read.
      if (String(input).includes("/run-groups/readiness")) {
        return Response.json({ lanes: [] });
      }
      trialReads += 1;
      const settled = jobReads >= 2;
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: settled,
        grading_retry_reason: settled ? null : "grading replacement is active",
        grading_retry_job_id: REPLACEMENT_JOB,
        grading_retry_job_status: settled ? "succeeded" : "pending",
      });
    }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  render(
    <LiveQueryProvider client={queryClient}>
      
        <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
      
    </LiveQueryProvider>,
  );

  expect(
    await appears(/** Observe the protected grading action. */ () => screen.queryByRole("button", { name: "retrying grading" })),
  ).toBeInTheDocument();
  await vi.waitFor(() => expect(jobReads).toBe(1));
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(jobReads).toBe(1);
  expect(streamSubjects()).toEqual([`job:${REPLACEMENT_JOB}`]);
  await act(async () => { emitChange([`job:${REPLACEMENT_JOB}`]); });
  expect(
    await appears(/** Observe the protected grading action. */ () => screen.queryByRole("button", { name: "grading retry succeeded" })),
  ).toBeInTheDocument();
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["trial", TRIAL] });
  await screen.findByRole("button", { name: "Retry grading" });
  // One read to learn of the replacement, one after it finished; the one change
  // in between re-read the job row.
  expect(trialReads).toBe(2);
  expect(jobReads).toBe(2);
});

it("refreshes again when a second replacement lands with the same terminal status", async () => {
  // Codex PR 395 r6: succeeded -> succeeded under a new job id is a second
  // finish; keying the refresh on status alone would miss it.
  const SECOND_JOB = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
  let posts = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts += 1;
        return Response.json({
          job_id: posts === 1 ? REPLACEMENT_JOB : SECOND_JOB,
          status: "pending",
          retry_of_trial_id: TRIAL,
        });
      }
      if (String(input).includes("/jobs/")) {
        return Response.json(jobRow(SECOND_JOB, "succeeded"));
      }
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id:
          posts === 0 ? null : posts === 1 ? REPLACEMENT_JOB : SECOND_JOB,
        grading_retry_job_status: posts === 0 ? null : "succeeded",
      });
    }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  await userEvent.click(
    await screen.findByRole("button", { name: "Retry grading" }),
  );
  await waitFor(() =>
    expect(
      invalidate.mock.calls.filter(
        ([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(["trial", TRIAL]),
      ),
    ).toHaveLength(1),
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "Retry grading" }),
  );
  await waitFor(() =>
    expect(
      invalidate.mock.calls.filter(
        ([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(["trial", TRIAL]),
      ),
    ).toHaveLength(2),
  );
});

it("clips a long failure message in the header and keeps the full text in the tooltip", async () => {
  // Codex PR 395 r6: the header is a fixed 45px row; a provider error can be
  // hundreds of characters.
  const message = `judge refused: ${"x".repeat(400)}`;
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: null,
        attempt_failure: {
          phase: "verifier",
          code: "judge_model_unsupported",
          message,
          retryable: false,
        },
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  const note = await screen.findByTitle(message);
  expect(note).toHaveClass("max-w-[28rem]");
  expect(screen.getByText(message)).toHaveClass("truncate");
  expect(screen.getByText(/same judge will fail again/)).toBeInTheDocument();
});

it("keeps the ordinary retry for a non-judge verifier failure", async () => {
  // Codex PR 395 r4: a task image that will not build fails under every
  // judge; steering to the picker would be wrong, and the retry stays.
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: null,
        attempt_failure: {
          phase: "verifier",
          code: "task_image_build_failed",
          message: "tests: Dockerfile step 4 failed",
          retryable: false,
        },
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeEnabled();
  expect(screen.getByText(/not a judge problem/)).toBeInTheDocument();
  expect(screen.queryByText(/same judge will fail again/)).not.toBeInTheDocument();
});

it("refreshes the trial when the first state seen after a retry is already terminal", async () => {
  // Codex PR 395 r4: a replacement can finish between the POST and the next
  // read; the trial-wide refresh must not depend on having seen it active.
  let posted = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") {
        posted = true;
        return Response.json({
          job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
          status: "pending",
          retry_of_trial_id: TRIAL,
        });
      }
      if (String(input).includes("/jobs/")) return Response.json(jobRow(REPLACEMENT_JOB, "succeeded"));
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: posted ? "26af7554-ad7d-4141-b9bb-d31b12933aa0" : null,
        grading_retry_job_status: posted ? "succeeded" : null,
      });
    }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  await userEvent.click(
    await screen.findByRole("button", { name: "Retry grading" }),
  );

  expect(
    await appears(/** Observe the protected grading action. */ () => screen.queryByRole("button", { name: "grading retry succeeded" })),
  ).toBeInTheDocument();
  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["trial", TRIAL] }),
  );
});

it("says when the source ran without a judge and keeps both actions", async () => {
  // Codex PR 395 r5: a deterministic verifier regrades fine without a judge;
  // a judge-graded task stays unscored, so the control says so rather than
  // hiding the retry it cannot know is wrong.
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: null,
        grading_source_judge: null,
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeEnabled();
  expect(screen.getByRole("button", { name: "Change judge" })).toBeEnabled();
  const hint = screen.getByText(/this run had no judge/);
  // Codex PR 395 r8: the header is a fixed 45px row; the hint stays one line.
  expect(hint).toHaveClass("truncate");
  expect(hint).toHaveAttribute("title", expect.stringMatching(/change the judge$/));
});

it("offers another regrade beside a finished replacement", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) =>
      String(input).includes("/jobs/") ? Response.json(jobRow(REPLACEMENT_JOB, "failed")) : Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
        grading_retry_job_status: "failed",
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(
    await appears(/** Observe the protected grading action. */ () => screen.queryByRole("button", { name: "grading retry failed" })),
  ).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry grading" })).toBeEnabled();
});

it("reports a failed retry-state request instead of hiding the control", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ detail: "retry state unavailable" }, { status: 503 })),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByText("retry state unavailable"),
  ).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
});

it.each([REPLACEMENT_TASK, null])("shows a terminal replacement with its actual task %s", async (taskId) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) =>
      String(input).includes("/jobs/") ? Response.json({ ...jobRow(REPLACEMENT_JOB, "failed"), task_id: taskId, navigation_task_id: taskId }) : Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: false,
        grading_retry_reason: "grading replacement failed",
        grading_retry_job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
        grading_retry_job_status: "failed",
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  if (taskId) {
    const action = await appears(/** Observe the authorized replacement. */ () =>
      screen.queryByRole("button", { name: "grading retry failed" }));
    const navigated = Promise.withResolvers<string>();
    push.mockImplementationOnce(navigated.resolve);
    await act(async () => {
      fireEvent.click(action);
      await navigated.promise;
    });
    expect(push).toHaveBeenCalledExactlyOnceWith(`/tasks/${taskId}?job=${REPLACEMENT_JOB}`);
  } else {
    const settled = Promise.withResolvers<void>();
    const stop = queryClient.getQueryCache().subscribe(/** Track the job response rather than the unchanged status label. */ (event) => {
      if (event.query.queryKey[0] === "job" && event.query.queryKey[1] === REPLACEMENT_JOB && event.query.state.status === "success") {
        settled.resolve();
      }
    });
    try {
      await outsideAct(settled.promise);
    } finally {
      stop();
    }
    expect(screen.getByText(`grading retry failed · ${REPLACEMENT_JOB}`)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /grading retry failed/ })).not.toBeInTheDocument();
  }
});

it("normalizes a non-JSON accepted retry response", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("accepted", { status: 202 })),
  );

  await expect(retryTrialGrading(TRIAL)).rejects.toThrow(
    "Grading retry returned an invalid response",
  );
});

it("launches Harbor in one click and preserves a downloadable history without a dialog", async () => {
  const user = userEvent.setup();
  const jobId = "26af7554-ad7d-4141-b9bb-d31b12933aa0";
  const result = { job_id: jobId, source_trial_id: TRIAL, status: "succeeded", agent: "codex", model: "gpt-5.4", report: { summary: "Original report" }, error: null, created_at: "2026-10-12T12:30:00Z", result_recorded_at: "2026-10-12T12:31:00Z", report_available: true };
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/report")) return new Response("# Original report\n\nSaved evidence");
    if (url.includes("/analyses?")) return Response.json({ items: [result], total: 1 });
    if (url.endsWith("/analyze") && init?.method === "POST") return Response.json(result);
    if (url.endsWith(`/analyses/${jobId}`)) return Response.json(result);
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={queryClient}><TrialAnalysisControl trialId={TRIAL} devUserId="dev-contributor" agent="codex" model="gpt-5.4" /></QueryClientProvider>);
  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  expect(await screen.findByRole("heading", { name: "Original report" })).toBeVisible();
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Download Markdown" })).toHaveAttribute("href", expect.stringContaining(`/analyses/${jobId}/report`));
  await user.click(screen.getByRole("button", { name: "History" }));
  expect(await screen.findByRole("heading", { name: "Analysis history" })).toBeVisible();
  expect(await screen.findByRole("button", { name: /succeeded · codex/ })).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Analyze" }));
  await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(2));
  expect(window.location.search).toContain(jobId);
});

it("opens the running analysis without spending on another run", async () => {
  const result = { job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0", source_trial_id: TRIAL, status: "running", agent: "codex", model: "gpt-5.4", report: null, error: null };
  const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(async () => Response.json(result));
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={queryClient}><TrialAnalysisControl trialId={TRIAL} devUserId="dev-contributor" agent="codex" model="gpt-5.4" /></QueryClientProvider>);
  const analyzing = await screen.findByRole("button", { name: "Analyzing…" });
  expect(screen.queryByRole("region", { name: "Harbor analysis" })).not.toBeInTheDocument();
  await userEvent.click(analyzing);
  expect(screen.getByRole("region", { name: "Harbor analysis" })).toBeVisible();
  expect(await screen.findByText("Harbor is analyzing the retained trajectory…")).toBeVisible();
  expect(fetchMock.mock.calls.every((call) => call[1]?.method !== "POST")).toBe(true);
});

it("shows launch failures and credential repair inline", async () => {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({ detail: { code: "no_credential", message: "Register a credential to continue" } }, { status: 409 });
    if (String(input).endsWith("analysis-readiness")) return Response.json({ artifact_available: true, agent: "codex", model: "gpt-5.4", credential_required: true, runnable: false, blocked_code: "no_credential", blocked_reason: "Register a credential", credential_options: [], preselected_credential_id: null, platform_gateway_available: false, platform_gateway_reason: null });
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><TrialAnalysisControl trialId={TRIAL} devUserId="dev-contributor" agent="codex" model="gpt-5.4" /></QueryClientProvider>);
  await userEvent.click(await screen.findByRole("button", { name: "Analyze" }));
  expect(await screen.findByText("Register a credential to continue")).toBeVisible();
  expect(screen.getByRole("link", { name: "Manage credentials" })).toBeVisible();
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});

it.each(["agent-trajectory", "agent-transcript"] as const)(
  "renders complete ATIF from a %s trace as transcript UI with its download",
  async (kind) => {
    const row: TrialTrace = { ...ROW, kind };
    const text = JSON.stringify({
      schema_version: "ATIF-v1.7",
      agent: { name: "codex", model_name: "gpt-5.4" },
      steps: [
        {
          step_id: 1,
          source: "agent",
          message: "Inspecting the task",
          tool_calls: [
            { tool_call_id: "call-1", function_name: "exec", arguments: {} },
          ],
        },
        { step_id: 2, source: "agent", message: "## Recorded answer" },
      ],
    });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const { steps, ...metadata } = JSON.parse(text);
      if (url.includes("/display/chunks?")) return Response.json({ state: "ready", revision: "r1", chunks: steps.map((step: unknown, index: number) => ({ chunk_index: index, step_index: index, part_index: 0, part_count: 1, content: JSON.stringify(step) })), next_offset: null });
      if (url.includes("/display?")) return Response.json({ state: "ready", revision: "r1", metadata: { ...metadata, step_count: steps.length }, chunk_count: steps.length, total_bytes: text.length, reason: null });
      return Response.json({ name: row.name, kind: row.kind, media_type: row.mediaType, size_bytes: row.sizeBytes, modified_at: row.modifiedAt, truncated: false, text });
    }));
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const user = userEvent.setup();

    render(
      <QueryClientProvider client={queryClient}>
        <Traces
          trialId={TRIAL}
          devUserId="dev-contributor"
          rows={[row]}
          isPending={false}
          transcript={BASE_TRANSCRIPT}
          capabilities={CAPS}
        />
      </QueryClientProvider>,
    );

    await user.click(
      screen.getByRole("button", { name: /agent\/trajectory\.json/i }),
    );

    expect(
      await screen.findByRole("heading", { name: "Recorded answer" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/schema_version/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "download" })).toBeInTheDocument();
  },
);

it("shows no thinking total in Traces while the prepared trajectory has pages left", async () => {
  const steps = [
    { step_id: 1, source: "agent", reasoning_content: "Plan the edit.", message: "First turn", metrics: { prompt_tokens: 300, completion_tokens: 80, extra: { output_tokens_details: { thinking_tokens: 43 } } } },
    { step_id: 2, source: "agent", reasoning_content: "Check it.", message: "Second turn", metrics: { prompt_tokens: 310, completion_tokens: 60, extra: { output_tokens_details: { thinking_tokens: 117 } } } },
  ];
  const metadata = { schema_version: "ATIF-v1.7", agent: { name: "claude-code", model_name: "claude-sonnet-5" } };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname.endsWith("/display/chunks")) {
      const offset = Number(url.searchParams.get("offset") ?? 0);
      const chunk = { chunk_index: offset, step_index: offset, part_index: 0, part_count: 1, content: JSON.stringify(steps[offset]) };
      return Response.json({ state: "ready", revision: "r1", chunks: [chunk], next_offset: offset + 1 < steps.length ? offset + 1 : null });
    }
    if (url.pathname.endsWith("/display")) return Response.json({ state: "ready", revision: "r1", metadata: { ...metadata, step_count: steps.length }, chunk_count: steps.length, total_bytes: 900, reason: null });
    return Response.json({});
  }));
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Traces trialId={TRIAL} devUserId="dev-contributor" rows={[ROW]} isPending={false} transcript={BASE_TRANSCRIPT} capabilities={CAPS} />
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("button", { name: /agent\/trajectory\.json/i }));

  expect(await screen.findByText(/300↓ 80↑ 43 thinking/)).toBeInTheDocument();
  expect(screen.queryByText("43 thinking")).not.toBeInTheDocument();
});

// Review: jsdom has no layout and this repo has no browser test harness; this
// class check failed before the fix, and the 390 px walk is in the PR body.
it("allows trace filenames to wrap without overlapping their labels", () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Traces trialId={TRIAL} devUserId="dev-contributor" rows={[ROW]} isPending={false} transcript={BASE_TRANSCRIPT} capabilities={CAPS} />
    </QueryClientProvider>,
  );

  expect(screen.getByText("agent/trajectory.json")).toHaveClass("min-w-0", "break-all");
  expect(screen.getByText(/recorded trajectory/)).toHaveClass("shrink-0");
  expect(screen.getByRole("button", { name: "download" })).toBeInTheDocument();
});

it("keeps an unparseable trace as raw text", async () => {
  const row: TrialTrace = {
    ...ROW,
    name: "harbor.log",
    kind: "harbor-log",
    mediaType: "text/plain",
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        name: row.name,
        kind: row.kind,
        media_type: row.mediaType,
        size_bytes: row.sizeBytes,
        modified_at: row.modifiedAt,
        truncated: false,
        text: "harbor retained this diagnostic line",
      }),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const user = userEvent.setup();

  render(
    <QueryClientProvider client={queryClient}>
      <Traces
        trialId={TRIAL}
        devUserId="dev-contributor"
        rows={[row]}
        isPending={false}
        transcript={BASE_TRANSCRIPT}
        capabilities={CAPS}
      />
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("button", { name: /harbor\.log/i }));

  expect(
    await screen.findByText("harbor retained this diagnostic line"),
  ).toBeInTheDocument();
});

it("cancels an open trace's read when the list unmounts", async () => {
  const signals: (AbortSignal | null | undefined)[] = [];
  vi.stubGlobal("fetch", vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
    signals.push(init?.signal);
    return new Promise<Response>(() => {});
  }));
  const user = userEvent.setup();
  const view = render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Traces trialId={TRIAL} devUserId="dev-contributor" rows={[{ ...ROW, sizeBytes: 9_000_000, truncated: true }]} isPending={false} transcript={BASE_TRANSCRIPT} capabilities={CAPS} />
    </QueryClientProvider>,
  );
  await user.click(screen.getByRole("button", { name: /trajectory\.json/ }));
  await waitFor(() => expect(signals).toHaveLength(1));
  view.unmount();
  await waitFor(() => expect(signals[0]?.aborted).toBe(true));
});

it("reads an opted-in 204 trajectory preview as a file no longer on disk, never as a failure", async () => {
  const previews: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (!url.includes("/artifacts/")) return new Response(null, { status: 404 });
    previews.push(url);
    return new Response(null, { status: 204 });
  }));
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Traces trialId={TRIAL} devUserId="dev-contributor" rows={[ROW]} isPending={false} transcript={BASE_TRANSCRIPT} capabilities={CAPS} />
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("button", { name: /trajectory\.json/ }));

  expect(await screen.findByText("This file is no longer on disk.")).toBeInTheDocument();
  expect(screen.queryByText(/Failed to read/)).not.toBeInTheDocument();
  expect(previews).toEqual([expect.stringMatching(/\/artifacts\/agent\/trajectory\.json\?empty_if_unavailable=true$/)]);
});

it("labels a cut row by what the view shows: a log's tail, an output's head, an agent trace whole", () => {
  // read_artifact serves a log's last MAX_ARTIFACT_BYTES and an output's first; agent traces load whole.
  const rows: TrialTrace[] = [
    { ...ROW, name: "harbor.log", kind: "harbor-log", mediaType: "text/plain", sizeBytes: 9_000_000, truncated: true },
    { ...ROW, name: "outputs/report.md", kind: "output-file", mediaType: "text/markdown", sizeBytes: 9_000_000, truncated: true },
    { ...ROW, sizeBytes: 9_000_000, truncated: true },
  ];
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Traces trialId={TRIAL} devUserId="dev-contributor" rows={rows} isPending={false} transcript={BASE_TRANSCRIPT} capabilities={CAPS} />
    </QueryClientProvider>,
  );
  expect(screen.getByRole("button", { name: /harbor\.log/ })).toHaveTextContent(/last 4 MiB/);
  expect(screen.getByRole("button", { name: /report\.md/ })).toHaveTextContent(/first 4 MiB/);
  expect(screen.getByRole("button", { name: /trajectory\.json/ })).not.toHaveTextContent(/4 MiB/);
});

it.each([false, true])("uses the readiness credential unless explicitly overridden (override=%s)", async (override) => {
  const user = userEvent.setup();
  const credentialId = "7634aa87-8086-4c1a-9b1b-6c81bce40462";
  const preselectedId = "4634aa87-8086-4c1a-9b1b-6c81bce40462";
  const requests: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/analyze") && init?.method === "POST") {
      requests.push(JSON.parse(String(init.body)));
      return Response.json({ detail: { code: "credential_expired", message: "Replace the revoked key" } }, { status: 409 });
    }
    if (String(input).endsWith("analysis-readiness")) {
      return Response.json({
        artifact_available: true, agent: "goose", model: "deepseek/deepseek-flash",
        credential_required: true, runnable: true, blocked_code: null, blocked_reason: null,
        credential_options: (override ? [preselectedId, credentialId] : [preselectedId]).map((id) => ({
          credential_id: id, provider: "deepseek", kind: "api_key",
          label: "Replacement DeepSeek key", fingerprint: "replacement-fingerprint", hint: "test-key",
          credential_source: "byo_api_key", health: "valid", usable: true,
          is_default: false, unusable_reason: null, created_at: "2026-10-12T12:30:00Z",
          last_used_at: null, expires_at: null, revoked_at: null,
        })),
        preselected_credential_id: preselectedId, platform_gateway_available: true,
        platform_gateway_reason: null,
      });
    }
    return new Response(null, { status: 404 });
  }));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <TrialAnalysisControl trialId={TRIAL} devUserId="dev-contributor" agent="goose" model="deepseek/deepseek-flash" />
  </QueryClientProvider>);
  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  const picker = await screen.findByRole("combobox", { name: "Credential" });
  if (override) await user.selectOptions(picker, credentialId);
  await user.click(screen.getByRole("button", { name: "Retry analysis" }));
  await waitFor(() => expect(requests).toEqual([{}, { credential_id: override ? credentialId : preselectedId }]));
});

it("parses retained analysis reports and labels them in the trace list", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([
    { name: "artifacts/analysis.json", kind: "analysis-report", media_type: "application/json", size_bytes: 42, modified_at: null, truncated: false },
    { name: "harbor.log", kind: "harbor-log", media_type: "text/plain", size_bytes: 12, modified_at: null, truncated: false },
  ])));
  const rows = await fetchTrialTraces(TRIAL);
  expect(rows).toHaveLength(2);
  render(<QueryClientProvider client={new QueryClient()}>
    <Traces trialId={TRIAL} devUserId="dev-contributor" rows={rows} isPending={false} transcript={BASE_TRANSCRIPT} capabilities={CAPS} />
  </QueryClientProvider>);
  expect(screen.getByRole("button", { name: /artifacts\/analysis.json.*analysis report/ })).toBeVisible();
  expect(screen.getByRole("button", { name: /harbor.log.*harbor process log/ })).toBeVisible();
});

it.each(["replacement", "none", "fetch-error"] as const)("reconciles credential selection after a failed launch (%s)", async (refresh) => {
  const user = userEvent.setup();
  const originalId = "7634aa87-8086-4c1a-9b1b-6c81bce40462";
  const replacementId = "4634aa87-8086-4c1a-9b1b-6c81bce40462";
  const requests: unknown[] = [];
  let readinessRequests = 0;
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/analyze") && init?.method === "POST") {
      requests.push(JSON.parse(String(init.body)));
      return Response.json({ detail: { code: "credential_expired", message: "Replace the revoked key" } }, { status: 409 });
    }
    if (String(input).endsWith("analysis-readiness")) {
      readinessRequests += 1;
      if (readinessRequests > 1 && refresh === "fetch-error") return new Response(null, { status: 503 });
      const options = readinessRequests === 1 ? [originalId] : refresh === "replacement" ? [replacementId] : [];
      return Response.json({
        artifact_available: true, agent: "goose", model: "deepseek/deepseek-flash",
        credential_required: true, runnable: options.length > 0, blocked_code: null, blocked_reason: null,
        credential_options: options.map((id) => ({
          credential_id: id, provider: "deepseek", kind: "api_key",
          label: id === originalId ? "Original key" : "Replacement key", fingerprint: id, hint: "test-key",
          credential_source: "byo_api_key", health: "valid", usable: true,
          is_default: false, unusable_reason: null, created_at: "2026-10-12T12:30:00Z",
          last_used_at: null, expires_at: null, revoked_at: null,
        })),
        preselected_credential_id: options[0] ?? null, platform_gateway_available: true,
        platform_gateway_reason: null,
      });
    }
    return new Response(null, { status: 404 });
  }));
  render(<QueryClientProvider client={queryClient}>
    <TrialAnalysisControl trialId={TRIAL} devUserId="dev-contributor" agent="goose" model="deepseek/deepseek-flash" />
  </QueryClientProvider>);
  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Credential" }), originalId);
  await user.click(screen.getByRole("button", { name: "Retry analysis" }));
  await waitFor(() => {
    expect(readinessRequests).toBe(2);
    expect(queryClient.isFetching()).toBe(0);
  });
  if (refresh === "replacement") await screen.findByRole("option", { name: "Replacement key" });
  if (refresh === "none") await waitFor(() => expect(screen.queryByRole("combobox", { name: "Credential" })).not.toBeInTheDocument());
  await user.click(screen.getByRole("button", { name: "Retry analysis" }));
  const expected = refresh === "none" ? {} : { credential_id: refresh === "replacement" ? replacementId : originalId };
  await waitFor(() => expect(requests).toEqual([{}, { credential_id: originalId }, expected]));
});
