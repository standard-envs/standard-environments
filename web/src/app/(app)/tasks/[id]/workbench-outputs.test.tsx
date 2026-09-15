/**
 * The workbench's run section used to show Transcript / Grades / Logs for
 * the active trial but never the agent's collected outputs or a way to
 * retry a failed grade — both already existed on the dedicated trial page.
 * A contributor reading the workbench for trial e0500b01 (gcpbatch lane)
 * saw no answer even though the agent wrote `app/answer.md`, retained
 * inside `artifacts/tmp/apex_final.tar.gz`.
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { GradeReport, Task, Transcript } from "@/contracts";
import * as authoringApi from "@/data/authoring-client";
import * as api from "@/data/client";
import * as datasetApi from "@/data/dataset-client";
import { queryKeys } from "@/data/hooks";
import * as runGroupsApi from "@/data/run-groups-client";
import * as trialStream from "@/data/trial-stream";

import { Workbench } from "./workbench";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const JOB_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const TRIAL_ID = "e0500b01-e52e-4635-934f-c329c85a432c";
const ARCHIVE = "artifacts/tmp/apex_final.tar.gz";

const TASK: Task = {
  id: TASK_ID,
  org: "acme",
  name: "audited-task",
  version: "1",
  digest: `sha256:${"a".repeat(64)}`,
  title: "Audited task",
  instruction: "Complete the task.",
  domain: "finance",
  state: "accepted",
  harborVersion: "1.4",
  contributorId: "dev-contributor",
  updatedAt: "2026-09-15T12:00:00Z",
  apps: [],
  gate: [],
  gatePassed: false,
  authorRunStatus: "not_applicable",
  provenance: "benchmark_reference",
};

const JOB: api.PlatformJob = {
  id: JOB_ID,
  taskId: TASK_ID,
  submittedAt: "2026-09-15T10:00:00-04:00",
  kind: "harbor_run",
  status: "succeeded",
  environment: "gcpbatch",
  cancelRequestedAt: null,
  estimatedUsd: null,
  trialIds: [TRIAL_ID],
  liveTrialIds: [],
};

const TRANSCRIPT: Transcript = {
  trialId: TRIAL_ID,
  agent: "codex",
  model: "gpt-5.4",
  modelProvider: "openai",
  status: "complete",
  startedAt: "2026-09-15T10:00:00Z",
  durationMs: 1000,
  costUsd: null,
  costMeasurementSource: null,
  tokens: { input: null, cache: null, output: null },
  steps: [],
};

const GRADE: GradeReport = {
  trialId: TRIAL_ID,
  aggregation: "reported",
  total: 0,
  reportedReward: 0,
  meanScore: null,
  entries: [],
};

const RETRY_STATE_UNAVAILABLE = {
  grading_retryable: false,
  grading_retry_reason: "trial has no retryable grading failure",
  grading_retry_job_id: null,
};

const DEFAULT_ARCHIVE_MEMBERS = [
  { name: "app/answer.md", media_type: "text/markdown", size_bytes: 5375 },
  { name: "app/report.pdf", media_type: "application/pdf", size_bytes: 2400 },
];

function archiveRow(members: readonly Record<string, unknown>[]) {
  return {
    name: ARCHIVE,
    kind: "output-archive",
    media_type: "application/gzip",
    size_bytes: 3183952,
    modified_at: "2026-09-15T15:32:26.967000Z",
    truncated: false,
    members,
  };
}

/**
 * Wire shapes verified 2026-09-15 against the running dev API for trial
 * e0500b01: GET /trials/{id}/artifacts (services/api/src/ge_api/services/
 * trial_artifacts.py::list_artifacts, _archive_members) and GET /trials/{id}
 * (services/api/src/ge_api/routers/trials.py, grading_retryable /
 * grading_retry_reason fields).
 */
function stubTrialFetch(
  fetchImpl: (input: RequestInfo | URL) => Promise<Response>,
) {
  vi.stubGlobal("fetch", vi.fn(fetchImpl));
}

/** Default `/artifacts` + `/trials/{id}` responder, used by most tests here. */
function defaultFetchImpl(retryState: Record<string, unknown> = RETRY_STATE_UNAVAILABLE) {
  return async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/artifacts")) {
      return Response.json([archiveRow(DEFAULT_ARCHIVE_MEMBERS)]);
    }
    return Response.json(retryState);
  };
}

async function renderActiveWorkbench(options: {
  retryState?: Record<string, unknown>;
  job?: Partial<api.PlatformJob>;
  fetchImpl?: (input: RequestInfo | URL) => Promise<Response>;
} = {}) {
  vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
    task: TASK,
    criteria: { aggregation: "weighted_mean", criteria: [] },
  });
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
  vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(TASK_ID);
  const fetchJob = vi
    .spyOn(api, "fetchJob")
    .mockResolvedValue({ ...JOB, ...options.job });
  vi.spyOn(api, "fetchTranscript").mockResolvedValue(TRANSCRIPT);
  vi.spyOn(api, "fetchGrade").mockResolvedValue(GRADE);
  vi.spyOn(api, "fetchAgentRoster").mockResolvedValue({
    items: [],
    total: 0,
    limit: 100,
    offset: 0,
  });
  vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue({
    lanes: [{
      provider: "gcpbatch",
      label: "GCP Batch",
      description: "GCP Batch (private VM pair)",
      supportsParallelism: false,
      acceptsDrafts: true,
      ready: true,
      reason: null,
    }],
  });
  // Never resolves: the live-preview stream is not what this test exercises,
  // and a real fetch/EventSource would otherwise escape the mocked network.
  vi.spyOn(trialStream, "streamTrial").mockReturnValue(new Promise(() => undefined));
  stubTrialFetch(options.fetchImpl ?? defaultFetchImpl(options.retryState));

  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(<Workbench taskId={TASK_ID} initialJobId={JOB_ID} />, { wrapper: Wrapper });
  const outputsTab = await screen.findByRole("tab", { name: "Outputs" });
  return { outputsTab, client, fetchJob };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", window.location.pathname);
});

it("workbench shows an Outputs tab listing app/answer.md from the collected archive", async () => {
  const user = userEvent.setup();
  const { outputsTab } = await renderActiveWorkbench();

  await user.click(outputsTab);
  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  expect(screen.getByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
  // Non-markdown members render as plain text, not a button (only Markdown
  // outputs open inline; every member still shows and gets its own download).
  expect(screen.getByText("app/report.pdf")).toBeInTheDocument();
});

it("workbench offers Retry grading in the toolbar for a retryable trial", async () => {
  await renderActiveWorkbench({
    retryState: {
      grading_retryable: true,
      grading_retry_reason: null,
      grading_retry_job_id: null,
    },
  });

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeInTheDocument();
});

it("workbench marks grading retry unavailable with the server's reason", async () => {
  await renderActiveWorkbench({
    retryState: {
      grading_retryable: false,
      grading_retry_reason: "grading replacement failed",
      grading_retry_job_id: null,
    },
  });

  const notice = await screen.findByText("grading retry unavailable");
  expect(notice).toHaveAttribute("title", "grading replacement failed");
});

it("workbench refetches outputs once the run reaches a terminal status (round 1 finding 1)", async () => {
  const user = userEvent.setup();
  let artifactCalls = 0;
  const { outputsTab, client, fetchJob } = await renderActiveWorkbench({
    // liveTrialIds, not trialIds: activeTrial comes from the still-running
    // job's live reference, exactly the case the finding names.
    job: { status: "running", trialIds: [], liveTrialIds: [TRIAL_ID] },
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        artifactCalls += 1;
        // First read: the run is mid-flight, so the archive is partial —
        // answer.md has not been written into it yet.
        const members = artifactCalls === 1
          ? [DEFAULT_ARCHIVE_MEMBERS[1]!]
          : DEFAULT_ARCHIVE_MEMBERS;
        return Response.json([archiveRow(members)]);
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(outputsTab);
  await user.click(await screen.findByRole("button", { name: /show 1 output/i }));
  expect(screen.queryByRole("button", { name: "app/answer.md" })).not.toBeInTheDocument();

  // The job's poll (usePlatformRun) lands a terminal status; simulate that
  // refetch directly rather than waiting out its real interval.
  fetchJob.mockResolvedValue({
    ...JOB,
    status: "succeeded",
    trialIds: [TRIAL_ID],
    liveTrialIds: [],
  });
  await act(async () => {
    await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, "dev-contributor") });
  });

  expect(await screen.findByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
  expect(artifactCalls).toBeGreaterThanOrEqual(2);
});

it("workbench resolves relative Markdown output links through the trial page's link boundary (round 1 finding 2)", async () => {
  const user = userEvent.setup();
  const NOTES_ANCHOR_PREFIX = "#output-";
  await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        return Response.json([archiveRow([
          { name: "app/answer.md", media_type: "text/markdown", size_bytes: 40 },
          { name: "app/notes.md", media_type: "text/markdown", size_bytes: 20 },
        ])]);
      }
      if (url.includes("/outputs/content")) {
        const member = new URL(url, "http://test").searchParams.get("member");
        const text =
          member === "app/answer.md"
            ? "See [notes](notes.md) for detail."
            : "# Notes\n\nSupporting detail.";
        return Response.json({
          name: member,
          media_type: "text/markdown",
          size_bytes: text.length,
          truncated: false,
          text,
        });
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  await user.click(screen.getByRole("button", { name: "app/answer.md" }));
  const link = await screen.findByRole("link", { name: "notes" });

  await user.click(link);

  // Without OutputLinkBoundary this click is a real navigation to the literal
  // relative href ("notes.md" against /tasks/{id}); wrapped, it resolves to
  // the retained output's own anchor instead.
  expect(window.location.hash.startsWith(NOTES_ANCHOR_PREFIX)).toBe(true);
  expect(await screen.findByRole("heading", { name: "Notes" })).toBeInTheDocument();
});

it("workbench shows a loading state while outputs are being fetched (round 1 finding 3a)", async () => {
  const user = userEvent.setup();
  const { outputsTab } = await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) return new Promise<Response>(() => undefined);
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(outputsTab);

  expect(await screen.findByText("loading outputs…")).toBeInTheDocument();
});

it("workbench explains that a run left no retained outputs (round 1 finding 3b)", async () => {
  const user = userEvent.setup();
  const { outputsTab } = await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        // Real trace kinds this trial has, none of them a retained output.
        return Response.json([
          { name: "agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json", size_bytes: 383444, modified_at: "2026-09-15T15:32:26.841000Z", truncated: false, members: [] },
          { name: "harbor.log", kind: "harbor-log", media_type: "text/plain", size_bytes: 2415, modified_at: "2026-09-15T15:37:51.692000Z", truncated: false, members: [] },
        ]);
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(outputsTab);

  expect(
    await screen.findByText("This run left no retained outputs."),
  ).toBeInTheDocument();
  expect(screen.queryByText("loading outputs…")).not.toBeInTheDocument();
});

it("workbench surfaces a failed outputs fetch with a retry that refetches (round 1 finding 3c)", async () => {
  const user = userEvent.setup();
  let artifactCalls = 0;
  const { outputsTab } = await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        artifactCalls += 1;
        if (artifactCalls === 1) {
          return new Response(null, { status: 503 });
        }
        return Response.json([archiveRow(DEFAULT_ARCHIVE_MEMBERS)]);
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(outputsTab);
  expect(
    await screen.findByRole("alert"),
  ).toHaveTextContent("Failed to load outputs");
  // Distinct from "empty": a fetch failure is not the same fact as "no files".
  expect(screen.queryByText("This run left no retained outputs.")).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Retry" }));

  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  expect(screen.getByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
});
