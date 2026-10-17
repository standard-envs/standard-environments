import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { JsonValue, Task, Transcript, VerifierModes } from "@/contracts";
import schemaWire from "@/data/__fixtures__/authoring-task-schema.json";
import codeReviewTask from "@/data/__fixtures__/code-review-team-task-toml.json";
import * as authoringApi from "@/data/authoring-client";
import * as api from "@/data/client";
import * as benchmarks from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as lanesApi from "@/data/run-groups-client";
import * as skillsApi from "@/data/skill2env-client";
import * as trialStream from "@/data/trial-stream";
import { IdentityProvider } from "@/lib/identity";

import { Workbench } from "./workbench";

const navigation = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => navigation }));

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const NEXT_TASK_ID = "5b0c2a7e-6f1d-4c3b-9a8e-2d4f6b8a0c1e";
const JOB_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const TRIAL_ID = "e0500b01-e52e-4635-934f-c329c85a432c";
const OWNER = "dev-contributor";
const TASK: Task = {
  id: TASK_ID, org: "code-review-team", name: "ge-d07-llm-judge", version: "8",
  digest: `sha256:${"a".repeat(64)}`, title: "ge-d07", instruction: "Review the change.",
  domain: null, state: "draft", visibility: "private", harborVersion: "1.4", contributorId: OWNER,
  updatedAt: "2026-10-17T12:00:00Z", apps: [], gate: [], gatePassed: false,
  authorRunStatus: "completed", provenance: "contributed", canEdit: true,
  taskToml: codeReviewTask.task_toml, config: codeReviewTask.config as Record<string, JsonValue>,
  verifierModes: codeReviewTask.verifier_modes as VerifierModes,
};
const JOB: api.PlatformJob = {
  id: JOB_ID, taskId: TASK_ID, submittedAt: "2026-10-17T10:00:00Z",
  kind: "harbor_run", status: "succeeded", environment: "docker",
  cancelRequestedAt: null, estimatedUsd: null, trialIds: [TRIAL_ID], liveTrialIds: [],
};
const TRANSCRIPT: Transcript = {
  trialId: TRIAL_ID, agent: "codex", model: "gpt-6-luna", modelProvider: "openai",
  credentialSource: "byo_api_key", judge: null, status: "complete",
  startedAt: "2026-10-17T10:00:00Z", durationMs: 1000, costUsd: null,
  costMeasurementSource: null, tokens: { input: null, cache: null, output: null },
  steps: [{ id: "step-1", kind: "final", name: "Final answer", detail: "Review written", durationMs: 10 }],
};

/** Mounts the real workbench on a finished run with hermetic API seams. */
function renderWorkbench(task: Task, initialTomlOpen = false) {
  vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({ task, criteria: { aggregation: "weighted_mean", criteria: [] } });
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
  vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(TASK_ID);
  vi.spyOn(api, "fetchJob").mockResolvedValue(JOB);
  vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
  vi.spyOn(api, "fetchTranscript").mockResolvedValue(TRANSCRIPT);
  vi.spyOn(api, "fetchGrade").mockResolvedValue(null);
  stubAgentRoster({ items: [], total: 0, limit: 100, offset: 0 });
  vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  vi.spyOn(lanesApi, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: [] });
  vi.spyOn(trialStream, "streamTrial").mockImplementation(() => new Promise(() => undefined));
  vi.spyOn(trialStream, "fetchTrialVerifier").mockResolvedValue({ trialId: TRIAL_ID, reward: null, rewardDetails: null, exceptionType: null });
  vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue([]);
  vi.spyOn(benchmarks, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(skillsApi, "fetchSkillSharingRequests").mockResolvedValue([]);
  vi.spyOn(skillsApi, "fetchSkillTaskHistory").mockResolvedValue({ versions: [], runs: [] });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
    String(input).endsWith("/authoring/task-schema")
      ? Response.json(schemaWire)
      : Response.json({ trial_id: TRIAL_ID, grading_retryable: false, grading_retry_reason: "none", grading_retry_job_id: null }),
  ));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <IdentityProvider initialIdentity={{ userId: OWNER, displayName: "Owner", role: "contributor", canReview: false }}>
      <QueryClientProvider client={client}>
        <Workbench taskId={TASK_ID} initialJobId={JOB_ID} initialTomlOpen={initialTomlOpen} />
      </QueryClientProvider>
    </IdentityProvider>,
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  navigation.push.mockReset();
  navigation.replace.mockReset();
  window.history.replaceState(null, "", "/");
});

it("opens task.toml beneath the run and keeps the run in view", async () => {
  const user = userEvent.setup();
  renderWorkbench(TASK);
  const toggle = await screen.findByRole("button", { name: "task.toml" });
  expect(toggle).toHaveAttribute("aria-pressed", "false");
  expect(screen.queryByRole("region", { name: "task.toml" })).not.toBeInTheDocument();

  await user.click(toggle);

  const panel = screen.getByRole("region", { name: "task.toml" });
  expect(toggle).toHaveAttribute("aria-pressed", "true");
  expect(new URL(window.location.href).searchParams.get("toml")).toBe("1");
  expect(screen.getByRole("tab", { name: "Transcript" })).toBeInTheDocument();
  const validator = await within(panel).findByRole("button", { name: "Edit steps.7.verifier.environment_mode" });
  expect(validator.parentElement).toHaveTextContent("separate");

  await user.click(within(panel).getByRole("button", { name: "Close task.toml" }));
  expect(screen.queryByRole("region", { name: "task.toml" })).not.toBeInTheDocument();
  expect(new URL(window.location.href).searchParams.has("toml")).toBe(false);
});

it("saves the owner's edit as the next version and opens it", async () => {
  const user = userEvent.setup();
  const save = vi.spyOn(authoringApi, "saveTaskConfigEdits").mockResolvedValue(NEXT_TASK_ID);
  renderWorkbench(TASK, true);
  const panel = await screen.findByRole("region", { name: "task.toml" });

  await user.click(await within(panel).findByRole("button", { name: "Edit verifier.environment_mode" }));
  await user.selectOptions(within(panel).getByRole("combobox", { name: "Environment mode" }), "separate");
  await user.click(within(panel).getByRole("button", { name: "Save as new version" }));

  expect(save).toHaveBeenCalledWith(TASK, schemaWire.schema_digest, [
    { op: "set", path: ["verifier", "environment_mode"], value: "separate" },
  ], expect.any(AbortSignal));
  expect(navigation.push).toHaveBeenCalledWith(`/tasks/${NEXT_TASK_ID}?toml=1`);
});

it("never navigates back to the saved task after the reader leaves mid-save", async () => {
  const user = userEvent.setup();
  let finish: (taskId: string) => void = () => undefined;
  const save = vi.spyOn(authoringApi, "saveTaskConfigEdits").mockImplementation(
    () => new Promise((resolve) => { finish = resolve; }),
  );
  const { unmount } = renderWorkbench(TASK, true);
  const panel = await screen.findByRole("region", { name: "task.toml" });
  await user.click(await within(panel).findByRole("button", { name: "Edit verifier.environment_mode" }));
  await user.selectOptions(within(panel).getByRole("combobox", { name: "Environment mode" }), "separate");
  await user.click(within(panel).getByRole("button", { name: "Save as new version" }));
  await waitFor(() => expect(save).toHaveBeenCalled());

  unmount();
  finish(NEXT_TASK_ID);
  await new Promise((resolve) => setTimeout(resolve, 0));

  expect((save.mock.calls[0][3] as AbortSignal).aborted).toBe(true);
  expect(navigation.push).not.toHaveBeenCalled();
});

it("keeps task.toml open when New run returns to the bare task", async () => {
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/tasks/${TASK_ID}?job=${JOB_ID}&toml=1`);
  renderWorkbench(TASK, true);

  await user.click(await screen.findByRole("button", { name: "New run" }));

  expect(navigation.replace).toHaveBeenCalledWith(`/tasks/${TASK_ID}?toml=1`);
});

it("shows a public task's task.toml without Edit", async () => {
  renderWorkbench({ ...TASK, visibility: "benchmark", contributorId: "someone-else", canEdit: false }, true);
  const panel = await screen.findByRole("region", { name: "task.toml" });

  expect(await within(panel).findByText(/Harbor \S+ · schema/)).toBeInTheDocument();
  expect(within(panel).queryByRole("button", { name: /^Edit / })).not.toBeInTheDocument();
});
