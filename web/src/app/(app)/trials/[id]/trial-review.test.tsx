import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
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

it("offers Analyze on a completed trial and renders Harbor's report", async () => {
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(new Response(null, { status: 404 }))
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
    );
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

  expect(
    await screen.findByRole("dialog", { name: "Trial analysis" }),
  ).toBeInTheDocument();
  expect(screen.getByText("The run completed the workbook update.")).toBeVisible();
  expect(fetchMock.mock.calls[1]?.[1]).toMatchObject({ method: "POST" });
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
