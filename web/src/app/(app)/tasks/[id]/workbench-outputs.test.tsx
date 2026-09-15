/**
 * The workbench's run section used to show Transcript / Grades / Logs for
 * the active trial but never the agent's collected outputs or a way to
 * retry a failed grade — both already existed on the dedicated trial page.
 * A contributor reading the workbench for trial e0500b01 (gcpbatch lane)
 * saw no answer even though the agent wrote `app/answer.md`, retained
 * inside `artifacts/tmp/apex_final.tar.gz`.
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { GradeReport, Task, Transcript } from "@/contracts";
import * as authoringApi from "@/data/authoring-client";
import * as api from "@/data/client";
import * as datasetApi from "@/data/dataset-client";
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

/**
 * Wire shapes verified 2026-09-15 against the running dev API for trial
 * e0500b01: GET /trials/{id}/artifacts (services/api/src/ge_api/services/
 * trial_artifacts.py::list_artifacts, _archive_members) and GET /trials/{id}
 * (services/api/src/ge_api/routers/trials.py, grading_retryable /
 * grading_retry_reason fields).
 */
function stubTrialFetch(retryState: Record<string, unknown>) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/artifacts")) {
        return Response.json([
          {
            name: ARCHIVE,
            kind: "output-archive",
            media_type: "application/gzip",
            size_bytes: 3183952,
            modified_at: "2026-09-15T15:32:26.967000Z",
            truncated: false,
            members: [
              { name: "app/answer.md", media_type: "text/markdown", size_bytes: 5375 },
              { name: "app/report.pdf", media_type: "application/pdf", size_bytes: 2400 },
            ],
          },
        ]);
      }
      return Response.json(retryState);
    }),
  );
}

async function renderActiveWorkbench(retryState: Record<string, unknown>) {
  vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
    task: TASK,
    criteria: { aggregation: "weighted_mean", criteria: [] },
  });
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
  vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(TASK_ID);
  vi.spyOn(api, "fetchJob").mockResolvedValue(JOB);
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
  stubTrialFetch(retryState);

  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(<Workbench taskId={TASK_ID} initialJobId={JOB_ID} />, { wrapper: Wrapper });
  return screen.findByRole("tab", { name: "Outputs" });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("workbench shows an Outputs tab listing app/answer.md from the collected archive", async () => {
  const user = userEvent.setup();
  const outputsTab = await renderActiveWorkbench({
    grading_retryable: false,
    grading_retry_reason: "trial has no retryable grading failure",
    grading_retry_job_id: null,
  });

  await user.click(outputsTab);
  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  expect(screen.getByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
  // Non-markdown members render as plain text, not a button (only Markdown
  // outputs open inline; every member still shows and gets its own download).
  expect(screen.getByText("app/report.pdf")).toBeInTheDocument();
});

it("workbench offers Retry grading in the toolbar for a retryable trial", async () => {
  await renderActiveWorkbench({
    grading_retryable: true,
    grading_retry_reason: null,
    grading_retry_job_id: null,
  });

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeInTheDocument();
});

it("workbench marks grading retry unavailable with the server's reason", async () => {
  await renderActiveWorkbench({
    grading_retryable: false,
    grading_retry_reason: "grading replacement failed",
    grading_retry_job_id: null,
  });

  const notice = await screen.findByText("grading retry unavailable");
  expect(notice).toHaveAttribute("title", "grading replacement failed");
});
