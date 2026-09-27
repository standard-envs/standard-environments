import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { Credential, Transcript } from "@/contracts";
import * as api from "@/data/client";
import type { JudgeSourceCatalog } from "@/data/client";
import { retryTrialGrading, type TrialTrace } from "@/data/trial-stream";
import type { ModuleCapabilities } from "@/modules/types";

import {
  shouldOfferRunFolder,
  shouldOfferTrialAnalysis,
  Traces,
  TrialAnalysisControl,
  TrialGradingRetryControl,
} from "./trial-review";

const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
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

afterEach(() => vi.unstubAllGlobals());

it("offers the run folder only to a viewer the trial is not redacted for", () => {
  expect(shouldOfferRunFolder(true, { ...BASE_TRANSCRIPT, canAnalyze: true })).toBe(true);
  expect(shouldOfferRunFolder(true, { ...BASE_TRANSCRIPT, canAnalyze: false })).toBe(false);
  expect(shouldOfferRunFolder(true, undefined)).toBe(false);
  expect(shouldOfferRunFolder(false, BASE_TRANSCRIPT)).toBe(false);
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
    state: "live",
    models: [{ slug: "gpt-5.6-sol", efforts: ["low", "ultra"], defaultEffort: "low" }],
    label: "codex — Codex CLI",
    credentialProvider: "openai",
    judgeSelector: "cli_name",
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
    env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol" },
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
      state: "live",
      models: [{ slug: "sh-0123abcd-judge-7b", efforts: [] }],
      label: "self-hosted — your servers",
      credentialProvider: "self_hosted",
      judgeSelector: "provider_route",
      credentialRequired: false,
      judgeRoutePrefix: "openai",
    },
  ]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([JUDGE_CREDENTIAL]);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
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

function jobRow(jobId: string, status: string) {
  return {
    job_id: jobId,
    task_id: null,
    submitted_at: "2026-09-15T16:00:00+00:00",
    kind: "grading-retry",
    status,
    environment: "docker",
  };
}

it("polls an active replacement to its terminal state without a remount", async () => {
  // Codex PR 395 r3: refetch-on-focus is off app-wide, so the chip must poll.
  // Codex PR 395 r6: the poll reads the job row, not the whole trial detail.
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
      trialReads += 1;
      const settled = jobReads >= 2;
      return Response.json({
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
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByRole("link", { name: "retrying grading" }),
  ).toBeInTheDocument();
  expect(
    await screen.findByRole("link", { name: "grading retry succeeded" }, { timeout: 5000 }),
  ).toBeInTheDocument();
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["trial", TRIAL] });
  await screen.findByRole("button", { name: "Retry grading" });
  // One read to learn of the replacement, one after it finished; every tick
  // in between hit the job row.
  expect(trialReads).toBe(2);
  expect(jobReads).toBeGreaterThanOrEqual(2);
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
    vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") {
        posted = true;
        return Response.json({
          job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
          status: "pending",
          retry_of_trial_id: TRIAL,
        });
      }
      return Response.json({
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
    await screen.findByRole("link", { name: "grading retry succeeded" }),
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
    vi.fn(async () =>
      Response.json({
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
    await screen.findByRole("link", { name: "grading retry failed" }),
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
    await screen.findByText("Trial traces request failed with HTTP 503"),
  ).toBeInTheDocument();
});

it("links to a terminal grading replacement with its real status", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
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

  const link = await screen.findByRole("link", { name: "grading retry failed" });
  expect(link).toHaveAttribute(
    "href",
    "/runs?q=26af7554-ad7d-4141-b9bb-d31b12933aa0",
  );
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

it("opens a setup dialog, launches on an exact route, and renders Harbor's report", async () => {
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(new Response(null, { status: 404 })) // GET .../analysis
    .mockResolvedValueOnce(
      Response.json({
        artifact_available: true,
        agent: "antigravity-cli",
        model: "gemini-3.7-flash-medium",
        credential_required: false,
        runnable: true,
        blocked_code: null,
        blocked_reason: null,
        credential_options: [],
        preselected_credential_id: null,
        platform_gateway_available: true,
        platform_gateway_reason: null,
      }),
    ) // GET .../analysis-readiness
    .mockResolvedValueOnce(
      Response.json(
        {
          job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
          source_trial_id: TRIAL,
          status: "succeeded",
          agent: "antigravity-cli",
          model: "gemini-3.7-flash-medium",
          report: {
            summary: "The run completed the workbook update.",
            checks: {
              reward_hacking: {
                outcome: "pass",
                explanation: "The trajectory shows legitimate work.",
              },
            },
          },
          error: null,
        },
        { status: 202 },
      ),
    ); // POST .../analyze
  vi.stubGlobal("fetch", fetchMock);
  const user = userEvent.setup();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialAnalysisControl
        trialId={TRIAL}
        devUserId="dev-contributor"
        agent="antigravity-cli"
        model="gemini-3.7-flash-medium"
      />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  const dialog = await screen.findByRole("dialog", { name: "Trial analysis" });
  // Clicking Analyze must open a setup control, not POST -- the dialog shows
  // the exact route before anything is submitted.
  expect(fetchMock.mock.calls[1]?.[0]).toContain("/analysis-readiness");
  expect(fetchMock).toHaveBeenCalledTimes(2);

  await user.click(await screen.findByRole("button", { name: "Launch analysis" }));

  expect(fetchMock.mock.calls[2]?.[1]).toMatchObject({ method: "POST" });
  expect(
    await screen.findByText("The run completed the workbook update."),
  ).toBeVisible();
  expect(dialog).toHaveAttribute("aria-label", "Trial analysis");
});

it("labels a retained analysis failure as a view action", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      Response.json({
        job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
        source_trial_id: TRIAL,
        status: "failed",
        agent: "antigravity-cli",
        model: "gemini-3.7-flash-medium",
        report: null,
        error: "Harbor retained no analysis report.",
      }),
    ),
  );
  const user = userEvent.setup();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialAnalysisControl
        trialId={TRIAL}
        devUserId="dev-contributor"
        agent="antigravity-cli"
        model="gemini-3.7-flash-medium"
      />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: "View analysis" }));

  expect(
    await screen.findByRole("dialog", { name: "Trial analysis" }),
  ).toHaveTextContent("Harbor retained no analysis report.");
});

it("shows the full blocked reason and a repair link when nothing is runnable", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/analysis-readiness")) {
        return Response.json({
          artifact_available: true,
          agent: "claude-code",
          model: "anthropic/claude-sonnet-5",
          credential_required: true,
          runnable: false,
          blocked_code: "no_credential",
          blocked_reason:
            "analysis requires one exact runnable credential; register a " +
            "anthropic credential to continue",
          credential_options: [],
          preselected_credential_id: null,
          platform_gateway_available: false,
          platform_gateway_reason: "not implemented",
        });
      }
      return new Response(null, { status: 404 });
    }),
  );
  const user = userEvent.setup();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialAnalysisControl
        trialId={TRIAL}
        devUserId="dev-contributor"
        agent="claude-code"
        model="anthropic/claude-sonnet-5"
      />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: "Analyze" }));

  // The full sentence, not a truncated fragment beside the button.
  expect(
    await screen.findByText(
      "analysis requires one exact runnable credential; register a " +
        "anthropic credential to continue",
    ),
  ).toBeVisible();
  expect(
    screen.getByRole("link", { name: "Manage credentials" }),
  ).toHaveAttribute("href", "/settings");
  expect(
    screen.queryByRole("button", { name: "Launch analysis" }),
  ).not.toBeInTheDocument();
});

it("requires an exact credential pick before Launch is enabled", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/analysis-readiness")) {
        return Response.json({
          artifact_available: true,
          agent: "claude-code",
          model: "anthropic/claude-sonnet-5",
          credential_required: true,
          runnable: true,
          blocked_code: null,
          blocked_reason: null,
          credential_options: [
            {
              credential_id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
              provider: "anthropic",
              kind: "api_key",
              label: "first key",
              fingerprint: "fp-1",
              hint: "sk-ant-...1111",
              credential_source: "byo_api_key",
              health: "valid",
              usable: true,
              is_default: false,
              unusable_reason: null,
              created_at: "2026-08-01T00:00:00Z",
              last_used_at: null,
              expires_at: null,
              revoked_at: null,
            },
            {
              credential_id: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
              provider: "anthropic",
              kind: "api_key",
              label: "second key",
              fingerprint: "fp-2",
              hint: "sk-ant-...2222",
              credential_source: "byo_api_key",
              health: "valid",
              usable: true,
              is_default: false,
              unusable_reason: null,
              created_at: "2026-08-02T00:00:00Z",
              last_used_at: null,
              expires_at: null,
              revoked_at: null,
            },
          ],
          preselected_credential_id: null,
          platform_gateway_available: false,
          platform_gateway_reason: "not implemented",
        });
      }
      return new Response(null, { status: 404 });
    }),
  );
  const user = userEvent.setup();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialAnalysisControl
        trialId={TRIAL}
        devUserId="dev-contributor"
        agent="claude-code"
        model="anthropic/claude-sonnet-5"
      />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  const launchButton = await screen.findByRole("button", { name: "Launch analysis" });
  // Two usable credentials and neither preselected: the API does not choose
  // one silently, so Launch must stay disabled until the user picks.
  expect(launchButton).toBeDisabled();

  await user.selectOptions(screen.getByRole("combobox"), "second key (anthropic)");
  expect(launchButton).toBeEnabled();
});

it("drops a stale credential pick on Recheck and never launches a removed id", async () => {
  const FIRST = "d13b3791-bba3-4ba8-a328-ad21f0696510";
  const SECOND = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
  function credentialWire(id: string, label: string) {
    return {
      credential_id: id,
      provider: "anthropic",
      kind: "api_key",
      label,
      fingerprint: `fp-${id}`,
      hint: "sk-ant-...1111",
      credential_source: "byo_api_key",
      health: "valid",
      usable: true,
      is_default: false,
      unusable_reason: null,
      created_at: "2026-08-01T00:00:00Z",
      last_used_at: null,
      expires_at: null,
      revoked_at: null,
    };
  }
  let readinessCalls = 0;
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/analysis-readiness")) {
      readinessCalls += 1;
      // After Recheck the second credential was revoked and dropped from
      // the runnable set; the first is now the sole, preselected option.
      const options =
        readinessCalls === 1
          ? [credentialWire(FIRST, "first key"), credentialWire(SECOND, "second key")]
          : [credentialWire(FIRST, "first key")];
      return Response.json({
        artifact_available: true,
        agent: "claude-code",
        model: "anthropic/claude-sonnet-5",
        credential_required: true,
        runnable: true,
        blocked_code: null,
        blocked_reason: null,
        credential_options: options,
        preselected_credential_id: readinessCalls === 1 ? null : FIRST,
        platform_gateway_available: false,
        platform_gateway_reason: "not implemented",
      });
    }
    if (url.includes("/analyze") && init?.method === "POST") {
      return Response.json(
        {
          job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
          source_trial_id: TRIAL,
          status: "pending",
          agent: "claude-code",
          model: "anthropic/claude-sonnet-5",
          report: null,
          error: null,
        },
        { status: 202 },
      );
    }
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal("fetch", fetchMock);
  const user = userEvent.setup();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialAnalysisControl
        trialId={TRIAL}
        devUserId="dev-contributor"
        agent="claude-code"
        model="anthropic/claude-sonnet-5"
      />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  await user.selectOptions(await screen.findByRole("combobox"), "second key (anthropic)");
  await user.click(await screen.findByRole("button", { name: "Recheck" }));

  // The stale pick (the now-removed second key) must not survive the
  // recheck -- the select falls back to the fresh preselection.
  const select = await screen.findByRole("combobox");
  await waitFor(() => expect(select).toHaveValue(FIRST));
  expect(within(select).queryByText("second key (anthropic)")).not.toBeInTheDocument();

  await user.click(await screen.findByRole("button", { name: "Launch analysis" }));

  const launchCall = fetchMock.mock.calls.find(
    ([requestInput, requestInit]) =>
      String(requestInput).includes("/analyze") &&
      (requestInit as RequestInit | undefined)?.method === "POST",
  );
  const body = JSON.parse(String(launchCall?.[1]?.body));
  expect(body.credential_id).toBe(FIRST);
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
          text,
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
