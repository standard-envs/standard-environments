import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { Transcript } from "@/contracts";
import { retryTrialGrading, type TrialTrace } from "@/data/trial-stream";
import type { ModuleCapabilities } from "@/modules/types";

import {
  shouldOfferTrialAnalysis,
  TrialAnalysisControl,
  TrialGradingRetryControl,
  Traces,
} from "./trial-review";

const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const CAPS: ModuleCapabilities = {
  canWrite: false,
  canReview: false,
  isAdmin: false,
};
const BASE_TRANSCRIPT: Transcript = {
  trialId: TRIAL,
  agent: "codex",
  model: "gpt-5.4",
  modelProvider: "openai",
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

  await expect(retryTrialGrading(TRIAL, "dev-contributor")).rejects.toThrow(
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
