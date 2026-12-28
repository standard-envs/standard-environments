import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { JUDGE_SOURCE_LEVELS } from "@/data/judge-source-levels.fixture";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EmptyRun } from "@/components/run-setup";
import type { AgentRosterEntry, Task } from "@/contracts";
import * as authoringApi from "@/data/authoring-client";
import * as agentCatalogApi from "@/data/agent-catalog-client";
import * as api from "@/data/client";
import { corpusTasksKey } from "@/data/corpus-task-hooks";
import { queryKeys } from "@/data/hooks";
import { modelsFrom, pickerOf, stubAgentRoster } from "@/data/roster.test-support";
import * as datasetApi from "@/data/dataset-client";
import * as runGroupsApi from "@/data/run-groups-client";
import * as startEnvApi from "@/data/start-env-client";
import * as teamPlansApi from "@/data/team-plans-client";
import * as trialApi from "@/data/trial-stream";
import { trialVerifierQuery } from "@/data/trial-verifier-query";
import { IdentityProvider } from "@/lib/identity";
import { emitChange, installFakeEventSource, LiveQueryProvider, markReady } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";

import { RunDataPending, Workbench } from "./workbench";

const navigation = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: navigation.push, replace: navigation.replace }),
}));

const LANES = [
  { provider: "docker", description: "this worker (docker or gke)", ready: true },
  { provider: "gcpbatch", description: "GCP Batch (private VM pair)", ready: true, sizesBootDisk: true },
] as const;
// A registry lane the API reports unavailable, with the reason it gives.
const UNAVAILABLE_GCP = {
  ...LANES[1],
  ready: false,
  reason: "runner_image_behind_contract: rebuild the runner image",
} as const;

beforeEach(() => {
  navigation.replace.mockClear();
  navigation.push.mockClear();
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([]);
  // Registry rows as the API returns them (RunGroupLaneReadinessRead).
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue({
    lanes: [
      { ...LANES[0], label: "Local Docker", acceptsDrafts: true, ready: true, reason: null },
      { ...LANES[1], label: "GCP Batch", acceptsDrafts: true, ready: true, reason: null },
    ],
  });
});

afterEach(/** Restore the readiness and stream mocks between cases. */ () => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe("workbench run actions", () => {
  it("rechecks lane readiness in the saved workbench", /** Start Docker with a refusal and make it ready on the next read. */ async () => {
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const task: Task = {
      id: taskId, org: "acme", name: "docker-task", version: "1",
      digest: `sha256:${"a".repeat(64)}`, title: "Docker task",
      instruction: "Complete the task.", domain: "finance", state: "accepted",
      harborVersion: "1.4", contributorId: "dev-contributor",
      updatedAt: "2026-09-02T12:00:00Z", apps: [], gate: [], gatePassed: false,
      authorRunStatus: "not_applicable", provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task, criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    stubAgentRoster({ items: [] });
    const docker = { ...LANES[0], label: "Local Docker", acceptsDrafts: true, reason: null };
    const readiness = vi.mocked(runGroupsApi.fetchRunGroupLaneReadiness)
      .mockResolvedValueOnce({ lanes: [{ ...docker, ready: false, reason: "daemon stopped" }] })
      .mockResolvedValue({ lanes: [docker] });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><Workbench taskId={taskId} /></QueryClientProvider>);

    const lanes = within(await screen.findByRole("combobox", { name: "run on" }));
    await lanes.findByRole("option", { name: /daemon stopped/ });
    await userEvent.click(screen.getByRole("button", { name: "Recheck readiness" }));
    await lanes.findByRole("option", { name: docker.description });
    expect(readiness).toHaveBeenCalledTimes(2);
  });

  /** Open the page of a version that comes with a start.sh, *tags* saying whether it holds a team. */
  function openPackage(tags: readonly string[], agent = openRouterAgent("aider", "vendor/model"), more: Partial<Task> = {}) {
    installFakeEventSource();
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const task: Task = {
      id: taskId, org: "acme", name: "package-task", version: "1", tags,
      digest: `sha256:${"a".repeat(64)}`, title: "Package task",
      instruction: "Complete the task.", domain: "finance", state: "draft",
      harborVersion: "1.4", contributorId: "dev-contributor",
      updatedAt: "2026-09-02T12:00:00Z", apps: [], gate: [], gatePassed: false,
      authorRunStatus: "not_applicable", provenance: "contributed", ...more,
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task, criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    const credentialId = agent.satisfyingCredentialId!;
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([{ id: credentialId, provider: "openrouter", kind: "api_key", label: "Test key", fingerprint: "test", hint: "test", credentialSource: "byo_api_key", health: "valid", usable: true, isDefault: true, createdAt: "2026-10-01T00:00:00Z" }]);
    stubAgentRoster({ items: [agent], total: 1, limit: 100, offset: 0 });
    vi.spyOn(startEnvApi, "fetchStartEnv").mockResolvedValue({
      names: [{ name: "JUDGE", optional: false }], logins: [],
      agent_logins: [{ credential_id: credentialId, clis: ["aider"] }], judge_logins: [],
      site_grades: true, verifier_in_place_names: ["REWARDKIT_JUDGE"], verifier_required_names: [],
      judge_env_prefix: "JUDGE_ENV_",
    });
    vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: [
      { provider: "docker", label: "Local Docker", description: "local", acceptsDrafts: true, ready: true, reason: null, supportsTeamHarness: true },
      { provider: "gcpbatch", label: "GCP Batch", description: "batch", acceptsDrafts: true, ready: true, reason: null, supportsTeamHarness: true, supportsStartSh: true,
        takesProvisioningModel: true, sizesBootDisk: true },
    ] });
    const posted = vi.spyOn(api, "startRun").mockRejectedValue(new Error("Batch is full"));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<LiveQueryProvider client={client}><Workbench taskId={taskId} /></LiveQueryProvider>);
    return { taskId, posted, credentialId };
  }

  it("runs a version that starts its own agents from the ordinary form, on the lane that can take it", async () => {
    const { taskId, posted } = openPackage([]);
    await userEvent.type(await screen.findByLabelText("JUDGE value"), "claude-code");
    expect(screen.getByRole("heading", { name: "Set up a run" })).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Harness" })).toBeNull();
    expect(document.body).not.toHaveTextContent("start.sh");
    expect(screen.getByRole("combobox", { name: "run on" })).toHaveValue("gcpbatch");
    // A lane that cannot run the version is not offered.
    expect(screen.queryByRole("option", { name: "local" })).toBeNull();
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "VM provisioning" }), "SPOT");
    // The header's Run and the form's are one launch.
    const [header, form] = screen.getAllByRole("button", { name: "▸ Run" });
    await waitFor(() => expect(form).toBeEnabled());
    // Either one waits for what the other does.
    fireEvent.change(screen.getByLabelText("boot disk (GB)"), { target: { value: "1" } });
    for (const button of [header!, form!]) expect(button).toBeDisabled();
    fireEvent.change(screen.getByLabelText("boot disk (GB)"), { target: { value: "" } });
    await userEvent.click(header!);

    expect(posted.mock.calls[0]?.[0]).toEqual({
      taskId, agent: "team-harness", sandbox: "gcpbatch", sandboxProvisioningModel: "SPOT", startEnv: { JUDGE: { value: "claude-code" } },
    });
    // A refused start says why and keeps what was filled in.
    expect(await screen.findByText(/Batch is full/)).toBeInTheDocument();
    expect(screen.getByLabelText("JUDGE value")).toHaveValue("claude-code");
  });

  /** Return the stored roster shared by the job and package launchers. */
  function stubTeam() {
    vi.spyOn(teamPlansApi, "preview").mockImplementation(async ({ tasks }) => ({
      trials: "1",
      tasks: Object.fromEntries(Object.keys(tasks).map((id) => [id, {
        members: [{ name: "lead", role: "lead", start: null, cli: "aider", model: "vendor/model", reasoning: null,
          model_in_command: true, reasoning_in_command: true }],
        trials: "1", lineups: "1", experiment: "", compute: null, pricing: null,
      }])),
    }));
  }

  it("runs a team from the ordinary form, with the login picked for one agent", async () => {
    stubTeam();
    const { taskId, posted, credentialId } = openPackage(["team-harness"]);
    await userEvent.click(await screen.findByLabelText("Configure lead"));
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Credential" }), credentialId);
    const run = screen.getAllByRole("button", { name: "▸ Run" })[1]!;
    await waitFor(() => expect(run).toBeEnabled());
    await userEvent.click(run);

    // Nothing says how it starts: the API reads that from task.toml.
    expect(posted.mock.calls[0]?.[0]).toEqual({ taskId, targets: [], sandbox: "gcpbatch", teamSeats: { lead: { credentialId } } });
    expect(await screen.findByText(/Batch is full/)).toBeInTheDocument();
    expect(screen.getByLabelText("Configure lead")).toHaveTextContent("Test key");
  });

  it.each([true, false])("renders pretrial diagnostics with a job URL supplied: %s", async (fromUrl) => {
    installFakeEventSource();
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const jobId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
    const task: Task = {
      id: taskId,
      org: "acme",
      name: "scheduled-task",
      version: "1",
      digest: `sha256:${"a".repeat(64)}`,
      title: "Scheduled task",
      instruction: "Complete the task.",
      domain: "finance",
      state: "accepted",
      harborVersion: "1.4",
      contributorId: "dev-contributor",
      updatedAt: "2026-09-02T12:00:00Z",
      apps: [],
      gate: [],
      gatePassed: false,
      authorRunStatus: "not_applicable",
      provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task,
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    const active = vi.spyOn(api, "fetchActiveJob");
    const pendingJob: api.PlatformJob = {
      id: jobId,
      taskId,
      submittedAt: "2026-09-02T14:34:45-04:00",
      submittedBy: "dev-contributor",
      kind: "harbor_run",
      status: "pending",
      environment: "gcpbatch",
      cancelRequestedAt: null,
      estimatedUsd: null,
      trialIds: [],
      liveTrialIds: [],
    };
    active.mockResolvedValue(pendingJob);
    vi.mocked(api.fetchJobLogs).mockResolvedValue([{
      phase: "execution", path: "harbor.log", status: "available",
      content: "retained pretrial diagnostic", truncated: false,
    }]);
    const fetchJob = vi.spyOn(api, "fetchJob").mockResolvedValue(pendingJob);
    const cancel = vi
      .spyOn(api, "cancelRun")
      .mockResolvedValue({ ...pendingJob, status: "cancelled" });
    stubAgentRoster({
      items: [],
      total: 0,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(
      new Promise(() => undefined),
    );
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <LiveQueryProvider client={client}>{children}</LiveQueryProvider>
    );

    render(<Workbench taskId={taskId} initialJobId={fromUrl ? jobId : undefined} />, {
      wrapper: Wrapper,
    });

    expect(await screen.findByText(jobId)).toBeInTheDocument();
    expect(screen.getByText("GCP Batch")).toBeInTheDocument();
    expect(screen.getByText("pending")).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Harness" })).not.toBeInTheDocument();
    await act(/** Confirm the active run view's subscription. */ async () => { markReady(); });
    const readiness = vi.mocked(runGroupsApi.fetchRunGroupLaneReadiness);
    const reads = readiness.mock.calls.length;
    await act(/** Deliver the readiness notice while run setup is closed. */ async () => { emitChange(["lane_readiness"]); });
    expect(readiness).toHaveBeenCalledTimes(reads);
    const cancelButton = screen.getByRole("button", { name: "Cancel" });
    expect(cancelButton).toBeEnabled();
    fetchJob.mockResolvedValue({ ...pendingJob, status: "cancelled" });
    await userEvent.click(cancelButton);
    expect(cancel).toHaveBeenCalledWith(jobId);
    expect(await screen.findByText("retained pretrial diagnostic")).toBeInTheDocument();
    expect(api.fetchJobLogs).toHaveBeenCalledWith(jobId);
    if (fromUrl) expect(active).not.toHaveBeenCalled();
    else expect(active).toHaveBeenCalled();
    await userEvent.click(await screen.findByRole("button", { name: "New run" }));
    if (fromUrl) {
      expect(navigation.replace).toHaveBeenCalledWith(`/tasks/${taskId}`);
    } else {
      const lanes = within(await screen.findByRole("combobox", { name: "run on" }));
      expect(lanes.getByRole("option", { name: LANES[0].description })).toBeEnabled();
      readiness.mockResolvedValue({
        lanes: [{ ...LANES[0], label: "Local Docker", acceptsDrafts: true, ready: false, reason: "daemon stopped" }],
      });
      await act(/** Confirm the reopened picker's subscription so it can catch up. */ async () => { markReady(); });
      expect(await lanes.findByRole("option", { name: /daemon stopped/ })).toBeInTheDocument();
      expect(readiness).toHaveBeenCalledTimes(reads + 1);
    }
  });

  it("offers a new run and no Cancel on a teammate's active run", /** Open a run someone else submitted. */ async () => {
    installFakeEventSource();
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const jobId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
    const task: Task = {
      id: taskId, org: "acme", name: "team-task", version: "1",
      digest: `sha256:${"a".repeat(64)}`, title: "Team task",
      instruction: "Complete the task.", domain: "finance", state: "accepted",
      harborVersion: "1.4", contributorId: "teammate",
      updatedAt: "2026-09-02T12:00:00Z", apps: [], gate: [], gatePassed: false,
      authorRunStatus: "not_applicable", provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task, criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    vi.spyOn(api, "fetchJob").mockResolvedValue({
      id: jobId, taskId, submittedAt: "2026-09-02T14:34:45-04:00", submittedBy: "teammate",
      kind: "harbor_run", status: "running", environment: "gcpbatch", cancelRequestedAt: null,
      estimatedUsd: null, trialIds: [], liveTrialIds: [],
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    stubAgentRoster({ items: [] });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<LiveQueryProvider client={client}><Workbench taskId={taskId} initialJobId={jobId} /></LiveQueryProvider>);
    expect(await screen.findByText("running")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "New run" }));
    expect(navigation.replace).toHaveBeenCalledWith(`/tasks/${taskId}`);
  });

  it("disables both run actions until the judge catalog loads", async () => {
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const model = "vendor/model";
    const agent = openRouterAgent("aider", model);
    const task: Task = {
      id: taskId,
      org: "acme",
      name: "catalog-gated-task",
      version: "1",
      digest: `sha256:${"a".repeat(64)}`,
      title: "Catalog gated task",
      instruction: "Complete the task.",
      domain: "finance",
      state: "accepted",
      harborVersion: "1.4",
      contributorId: "dev-contributor",
      updatedAt: "2026-08-31T12:00:00Z",
      apps: [],
      gate: [],
      gatePassed: false,
      authorRunStatus: "not_applicable",
      provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task,
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({
      items: [agent],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(
      new Promise(() => undefined),
    );
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const user = userEvent.setup();
    render(<Workbench taskId={taskId} />, { wrapper: Wrapper });

    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Harness" }),
      "aider",
    );

    const runActions = screen.getAllByRole("button", { name: "▸ Run" });
    expect(runActions).toHaveLength(2);
    expect(runActions[0]).toBeDisabled();
    expect(runActions[1]).toBeDisabled();
  });

  // Review, PR 1789: the header wraps instead of scrolling, so its run summary must wrap
  // too, or the parent clips its trailing judge and lane chips out of reach.
  it("wraps the header's run summary so its last chips stay reachable", async () => {
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const model = "vendor/model";
    const agent = openRouterAgent("aider", model);
    const task: Task = {
      id: taskId,
      org: "acme",
      name: "summary-wrap-task",
      version: "1",
      digest: `sha256:${"a".repeat(64)}`,
      title: "Catalog gated task",
      instruction: "Complete the task.",
      domain: "finance",
      state: "accepted",
      harborVersion: "1.4",
      contributorId: "dev-contributor",
      updatedAt: "2026-08-31T12:00:00Z",
      apps: [],
      gate: [],
      gatePassed: false,
      authorRunStatus: "not_applicable",
      provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task,
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({
      items: [agent],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(
      new Promise(() => undefined),
    );
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const user = userEvent.setup();
    render(<Workbench taskId={taskId} />, { wrapper: Wrapper });

    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Harness" }),
      "aider",
    );

    const judge = await screen.findByTitle("judge backend, model, and effort");
    expect(judge.parentElement).toHaveClass("flex-wrap");
  });

  it("clears the workbench launch overlay after a later raw harness read (2594)", async () => {
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const base = openRouterAgent("aider", "vendor/model");
    const credentialId = base.satisfyingCredentialId!;
    const routed = { ...base, credentialProvider: undefined, satisfyingCredentialId: undefined, satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven" as const, choices: [] },
      modelRoutes: [{ provider: "openrouter" as const, credentialId, credentialLabel: "Own key", gateway: "litellm" as const, catalog: { state: "gateway_proven" as const, choices: ["vendor/model"], freshness: "fresh" as const } }] };
    const task: Task = {
      canRun: true, id: taskId, org: "acme", name: "live-recovery", version: "1", digest: `sha256:${"a".repeat(64)}`,
      title: "Live recovery", instruction: "Complete the task.", domain: "finance", state: "accepted", harborVersion: "1.4",
      contributorId: "dev-contributor", updatedAt: "2026-08-31T12:00:00Z", apps: [], gate: [], gatePassed: false,
      authorRunStatus: "not_applicable", provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({ task, criteria: { aggregation: "weighted_mean", criteria: [] } });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({ items: [routed, { ...routed, name: "goose" }] });
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([{ id: credentialId, provider: "openrouter", kind: "api_key", label: "Test key", fingerprint: "test", hint: "test", credentialSource: "byo_api_key", health: "valid", usable: true, isDefault: true, createdAt: "2026-10-01T00:00:00Z" }]);
    const listing = vi.spyOn(api, "fetchCredentialModels")
      .mockResolvedValueOnce({ items: [], total: 0, freshness: "unavailable", reason: "provider_unavailable", liveAccountCatalog: true })
      .mockResolvedValue({ items: base.modelCatalog.models ?? [], total: 1, freshness: "fresh", liveAccountCatalog: true });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const Wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    const user = userEvent.setup();
    render(<Workbench taskId={taskId} />, { wrapper: Wrapper });
    await user.selectOptions(await screen.findByRole("combobox", { name: "Harness" }), "aider");
    expect(screen.getByText("vendor/model", { selector: '[data-entity-kind="model"]' })).toBeInTheDocument();
    await waitFor(() => expect(listing).toHaveBeenCalledTimes(1));
    await waitFor(() => { for (const button of screen.getAllByRole("button", { name: "▸ Run" })) expect(button).toBeDisabled(); });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "goose");
    await waitFor(() => { for (const button of screen.getAllByRole("button", { name: "▸ Run" })) expect(button).toBeEnabled(); });
    expect(screen.getByText("vendor/model", { selector: '[data-entity-kind="model"]' })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "goose model" })).toBeEnabled();
    expect(screen.queryAllByText(/provider is unavailable/i)).toHaveLength(0);
    expect(listing).toHaveBeenCalledTimes(2);
  });

  it.each([false, true])("respects task execution permission on both run actions: %s", async (canRun) => {
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const model = "vendor/model";
    const agent = openRouterAgent("aider", model);
    const task: Task = {
      canRun,
      id: taskId,
      org: "acme",
      name: "catalog-gated-task",
      version: "1",
      digest: `sha256:${"a".repeat(64)}`,
      title: "Catalog gated task",
      instruction: "Complete the task.",
      domain: "finance",
      state: "accepted",
      harborVersion: "1.4",
      contributorId: "dev-contributor",
      updatedAt: "2026-08-31T12:00:00Z",
      apps: [],
      gate: [],
      gatePassed: false,
      authorRunStatus: "not_applicable",
      provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task,
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({
      items: [agent],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([{ id: agent.satisfyingCredentialId!, provider: "openrouter", kind: "api_key", label: "Test key", fingerprint: "test", hint: "test", credentialSource: "byo_api_key", health: "valid", usable: true, isDefault: true, createdAt: "2026-10-01T00:00:00Z" }]);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const user = userEvent.setup();
    render(<Workbench taskId={taskId} />, { wrapper: Wrapper });

    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Harness" }),
      "aider",
    );

    const runActions = screen.getAllByRole("button", { name: "▸ Run" });
    expect(runActions).toHaveLength(2);
    await waitFor(() => {
      for (const action of runActions) {
        if (canRun) expect(action).toBeEnabled();
        else expect(action).toBeDisabled();
      }
    });
    if (!canRun) expect(runActions[0]).toHaveAttribute("title", "You do not have permission to run this task.");
  });
});

describe("editing a private fork", () => {
  /** The caller's own private fork, as the task preview reads it. */
  function forkTask(overrides: Partial<Task> = {}): Task {
    return {
      id: "5d0c1e2f-0000-4000-8000-0000000f0f0f",
      org: "dev-contributor",
      name: "apex-0001-fork",
      version: "1",
      digest: `sha256:${"a".repeat(64)}`,
      title: "Forked task",
      instruction: "Complete the task.",
      domain: "finance",
      state: "accepted",
      harborVersion: "1.4",
      contributorId: "dev-contributor",
      updatedAt: "2026-09-30T12:00:00Z",
      apps: [],
      gate: [],
      gatePassed: false,
      authorRunStatus: "not_applicable",
      provenance: "benchmark_reference",
      visibility: "private",
      canEdit: true,
      ...overrides,
    };
  }

  /** Renders the task workbench over this task, returning its query client. */
  function renderTask(task: Task) {
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task,
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(task.id);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({ items: [], total: 0, limit: 100, offset: 0 });
    vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <Workbench taskId={task.id} />
      </QueryClientProvider>,
    );
    return client;
  }

  it("publishes a fork with a hidden origin and then unpublishes that version", /** Follow server state after both writes. */ async () => {
    const task = forkTask({ isFork: true, forkOrigin: null });
    renderTask(task);
    await screen.findByRole("button", { name: "Edit" });
    /** Each PATCH returns the updated task version. */
    function updatedTask(visibility: "private" | "public_fork") {
      return Response.json({
        task_id: task.id, org: task.org, name: task.name, version: Number(task.version),
        digest: task.digest, archive_digest: `sha256:${"b".repeat(64)}`, state: task.state,
        provenance: task.provenance, visibility, contributor_id: task.contributorId,
        forked_from_digest: `sha256:${"c".repeat(64)}`, fork_origin: null,
        title: task.title, summary: null, domain: task.domain, category: null,
        difficulty: null, tags: [], profile_version: null, task_format_version: "1.4",
        has_structured_prompt: false, has_golden_trajectory: false, app_slugs: [],
        created_at: task.updatedAt, superseded_by_task_id: null,
        run_readiness: { runnable: true, admission: "ok", reason: null },
      });
    }
    const request = vi.spyOn(globalThis, "fetch").mockImplementation(
      /** The panel can issue unrelated reads between the two writes. */
      async (url, init) => {
        if (init?.method !== "PATCH") throw new Error(`Unexpected read: ${url}`);
        return updatedTask(JSON.parse(String(init.body)).visibility);
      },
    );
    const preview = vi.mocked(authoringApi.loadTaskPreviewWorkspace);
    preview.mockResolvedValueOnce({
      task: { ...task, visibility: "public_fork" },
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    await userEvent.click(screen.getByRole("button", { name: "Publish fork" }));
    expect(await screen.findByText("Published to signed-in users")).toBeInTheDocument();
    expect(request).toHaveBeenCalledWith(expect.stringContaining(`/tasks/${task.id}/visibility`),
      expect.objectContaining({ method: "PATCH", body: JSON.stringify({ visibility: "public_fork" }) }));
    const unpublish = screen.getByRole("button", { name: "Unpublish fork" });
    await waitFor(/** Wait for the first refresh. */ () => expect(unpublish).toBeEnabled());
    await userEvent.click(unpublish);
    await waitFor(/** The second refresh restores the action. */ () =>
      expect(screen.getByRole("button", { name: "Publish fork" })).toBeEnabled(),
    );
    expect(request).toHaveBeenCalledWith(expect.stringContaining(`/tasks/${task.id}/visibility`),
      expect.objectContaining({ method: "PATCH", body: JSON.stringify({ visibility: "private" }) }));
  });

  it("invalidates only the viewer's corpus-tasks cache when publishing or unpublishing a fork", /** Keep signed-in corpus catalog membership fresh without touching other users. */ async () => {
    const task = forkTask({ isFork: true });
    const client = renderTask(task);
    const viewerCorpusKey = corpusTasksKey("dev-contributor", { offset: 0, limit: 50 });
    const otherCorpusKey = corpusTasksKey("another-user", { offset: 0, limit: 50 });
    const emptyPage = { items: [], total: 0, limit: 50, offset: 0 };
    client.setQueryData(viewerCorpusKey, emptyPage);
    client.setQueryData(otherCorpusKey, emptyPage);
    await screen.findByRole("button", { name: "Publish fork" });
    vi.spyOn(authoringApi, "setForkPublication").mockResolvedValue(undefined);
    vi.mocked(authoringApi.loadTaskPreviewWorkspace).mockResolvedValueOnce({
      task: { ...task, visibility: "public_fork" },
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });

    await userEvent.click(screen.getByRole("button", { name: "Publish fork" }));
    expect(await screen.findByText("Published to signed-in users")).toBeInTheDocument();
    expect(client.getQueryState(viewerCorpusKey)?.isInvalidated).toBe(true);
    expect(client.getQueryState(otherCorpusKey)?.isInvalidated).toBe(false);

    client.setQueryData(viewerCorpusKey, emptyPage);
    expect(client.getQueryState(viewerCorpusKey)?.isInvalidated).toBe(false);
    const unpublish = screen.getByRole("button", { name: "Unpublish fork" });
    await waitFor(/** Wait for the first refresh. */ () => expect(unpublish).toBeEnabled());
    await userEvent.click(unpublish);
    await waitFor(/** Wait for the unpublish refresh to complete. */ () =>
      expect(screen.getByRole("button", { name: "Publish fork" })).toBeEnabled(),
    );
    expect(client.getQueryState(viewerCorpusKey)?.isInvalidated).toBe(true);
    expect(client.getQueryState(otherCorpusKey)?.isInvalidated).toBe(false);
  });

  it("keeps a refused fork private and shows the reason", /** Leave the status unchanged after a 403. */ async () => {
    renderTask(forkTask({ isFork: true }));
    await screen.findByRole("button", { name: "Edit" });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ detail: "Security approval required" }), { status: 403 }));
    await userEvent.click(screen.getByRole("button", { name: "Publish fork" }));
    expect(await screen.findByText("Security approval required")).toBeInTheDocument();
    expect(screen.getByText("Private fork")).toBeInTheDocument();
  });

  it.each([
    { isFork: false },
    { isFork: true, contributorId: "another-owner", canSavePrivate: true },
    { isFork: true, visibility: "private" as const, contributorId: "another-owner", canRun: false },
    { isFork: true, visibility: "public_fork" as const, contributorId: "another-owner", canRun: false },
  ])("withholds publication controls for %j", /** Only owners publish. Writers can copy a published version without running it. */ async (overrides) => {
    renderTask(forkTask(overrides));
    await screen.findAllByText(/apex-0001-fork/);
    expect(screen.queryByRole("button", { name: /^(un)?publish fork$/i })).not.toBeInTheDocument();
    if (overrides.canRun === false) {
      const fork = screen.queryByRole("button", { name: "Fork to edit" });
      if (overrides.visibility === "public_fork") expect(fork).toBeVisible();
      else expect(fork).not.toBeInTheDocument();
      expect(screen.getAllByRole("button", { name: "▸ Run" })[0]).toBeDisabled();
    }
  });

  it.each(["private", "public_fork"] as const)(
    "withholds publication controls for a read-only lab owner on %s fork",
    /** A lab identity owns no write capability even on its own fork. */ async (visibility) => {
      const task = forkTask({ isFork: true, contributorId: "dev-contributor", visibility });
      vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
        task,
        criteria: { aggregation: "weighted_mean", criteria: [] },
      });
      vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
      vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(task.id);
      vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
      stubAgentRoster({ items: [], total: 0, limit: 100, offset: 0 });
      vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
      vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <IdentityProvider initialIdentity={{ userId: "dev-contributor", displayName: "Dev Lab", role: "lab", canReview: false }}>
          <QueryClientProvider client={client}>
            <Workbench taskId={task.id} />
          </QueryClientProvider>
        </IdentityProvider>,
      );
      await screen.findAllByText(/apex-0001-fork/);
      expect(screen.queryByRole("button", { name: /^(un)?publish fork$/i })).not.toBeInTheDocument();
    },
  );

  it("opens the owner's draft of their private task", async () => {
    const open = vi
      .spyOn(authoringApi, "openTaskDraft")
      .mockResolvedValue("bc5c2804-e7c5-416f-b13f-5b6e61ef25cd");
    renderTask(forkTask());

    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));

    expect(open).toHaveBeenCalledWith(
      "5d0c1e2f-0000-4000-8000-0000000f0f0f",
      expect.any(AbortSignal),
    );
    expect(navigation.push).toHaveBeenCalledWith(
      "/tasks/drafts/bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
    );
  });

  // Code review, PR 577: a slow Edit that finished after the reader left still
  // pulled them onto the draft.
  it("drops a pending Edit's navigation once the page unmounts", async () => {
    let finish: (draftId: string) => void = () => undefined;
    const open = vi.spyOn(authoringApi, "openTaskDraft").mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    renderTask(forkTask());

    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
    cleanup();
    finish("bc5c2804-e7c5-416f-b13f-5b6e61ef25cd");
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(navigation.push).not.toHaveBeenCalled();
    expect(open.mock.calls[0]?.[1]?.aborted).toBe(true);
  });

  // Code review, PR 577: a saved private version is a draft with a passing gate,
  // so Submit offered human review of a task that "saves without review".
  it("offers Edit in place of Submit on the owner's current private version", async () => {
    renderTask(
      forkTask({
        state: "draft",
        gate: [{ id: "oracle", label: "oracle 1.0", status: "pass", kind: "check" }],
        gatePassed: true,
        authorRunStatus: "completed",
      }),
    );

    await screen.findAllByText(/apex-0001-fork/);
    expect(screen.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
  });

  // Code review, PR 577: a superseded private version is no longer editable, and
  // that brought Submit back, though private work is saved, not reviewed.
  it("offers no Submit on the owner's superseded private version either", async () => {
    renderTask(
      forkTask({
        state: "draft",
        canEdit: false,
        gate: [{ id: "oracle", label: "oracle 1.0", status: "pass", kind: "check" }],
        gatePassed: true,
        authorRunStatus: "completed",
      }),
    );

    await screen.findAllByText(/apex-0001-fork/);
    expect(screen.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
  });

  // Code review, PR 577: resuming a draft whose workspace was cached reopened the
  // older revision, and the next write was refused as stale.
  it("marks the resumed draft's cached workspace stale before opening it", async () => {
    const draftId = "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd";
    vi.spyOn(authoringApi, "openTaskDraft").mockResolvedValue(draftId);
    const client = renderTask(forkTask());
    client.setQueryData(queryKeys.draftAuthoring(draftId, "dev-contributor"), { cached: true });

    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));

    await waitFor(() => expect(navigation.push).toHaveBeenCalledWith(`/tasks/drafts/${draftId}`));
    expect(
      client.getQueryState(queryKeys.draftAuthoring(draftId, "dev-contributor"))?.isInvalidated,
    ).toBe(true);
  });

  // Code review, PR 577: My tasks' cached draft list missed the draft Edit made.
  it("marks the cached draft list stale once Edit opens a draft", async () => {
    vi.spyOn(authoringApi, "openTaskDraft").mockResolvedValue(
      "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
    );
    const client = renderTask(forkTask());
    client.setQueryData(queryKeys.draftList("dev-contributor"), []);

    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));

    await waitFor(() =>
      expect(navigation.push).toHaveBeenCalledWith(
        "/tasks/drafts/bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
      ),
    );
    expect(client.getQueryState(queryKeys.draftList("dev-contributor"))?.isInvalidated).toBe(
      true,
    );
  });

  it.each([
    ["an rfq_submitted task", { visibility: "rfq_submitted" as const }],
    ["a benchmark task", { visibility: "benchmark" as const }],
    ["a listed task", { visibility: "listed" as const }],
  ])("offers Submit and no Edit on %s", async (_label, overrides) => {
    renderTask(forkTask(overrides));

    expect(await screen.findByRole("button", { name: "Submit" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
  });

  // #908: review is the way to public, so only a public task's version is submitted.
  it.each([
    ["a shared task", { visibility: "shared" as const, contributorId: "dev-reviewer" }],
    ["a collaborative task", { visibility: "collaborative" as const, contributorId: "dev-reviewer" }],
    ["someone else's private task", { contributorId: "dev-reviewer" }],
  ])("offers no Submit on %s, only a fork", async (_label, overrides) => {
    renderTask(forkTask(overrides));

    expect(await screen.findByRole("button", { name: "Fork to edit" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
  });
});

describe("run section layout (487)", () => {
  it("run section bounds the set-up panel", async () => {
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const task: Task = {
      id: taskId,
      org: "acme",
      name: "scroll-task",
      version: "1",
      digest: `sha256:${"a".repeat(64)}`,
      title: "Scroll task",
      instruction: "Complete the task.",
      domain: "finance",
      state: "draft",
      harborVersion: "1.4",
      contributorId: "dev-contributor",
      updatedAt: "2026-09-23T12:00:00Z",
      apps: [],
      gate: [],
      gatePassed: false,
      authorRunStatus: "not_run",
      provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task,
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(taskId);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({ items: [], total: 0, limit: 100, offset: 0 });
    vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    render(<Workbench taskId={taskId} />, { wrapper: Wrapper });

    // The panel scrolls only if its parent is a bounded flex column that clips: the run
    // half of the section, which task.toml shares when open.
    const panel = (await screen.findByText("Set up a run")).parentElement as HTMLElement;
    const column = panel.parentElement as HTMLElement;
    expect([...column.classList]).toEqual(
      expect.arrayContaining(["flex", "min-h-0", "flex-1", "flex-col", "overflow-clip"]),
    );
    expect([...(column.parentElement as HTMLElement).classList]).toEqual(
      expect.arrayContaining(["flex", "min-h-0", "flex-col", "overflow-clip"]),
    );
    expect(column.parentElement?.tagName).toBe("SECTION");
    expect([...panel.classList]).toEqual(expect.arrayContaining(["min-h-0", "flex-1", "overflow-y-auto"]));
  });
});

describe("run ingestion", () => {
  it("shows retained Harbor dimensions when the task has no aggregate grade", async () => {
    vi.spyOn(trialApi, "fetchTrialVerifier").mockResolvedValue({
      trialId: "retained-trial", reward: { counterexample: 1, controls: 1 },
      rewardDetails: null, exceptionType: null,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <RunDataPending missing={["grade"]} trialId="retained-trial" userId="dev-contributor" />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/counterexample/i)).toBeInTheDocument();
    expect(screen.queryByText("Grades awaiting ingestion")).not.toBeInTheDocument();
  });

  it("reads the rewards again on Retry after a failed read", async () => {
    vi.spyOn(trialApi, "fetchTrialVerifier")
      .mockRejectedValueOnce(new Error("Trial traces request failed with HTTP 500"))
      .mockResolvedValue({
        trialId: "retained-trial", reward: { counterexample: 1 }, rewardDetails: null, exceptionType: null,
      });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <RunDataPending missing={["grade"]} trialId="retained-trial" userId="dev-contributor" />
      </QueryClientProvider>,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/counterexample/i)).toBeInTheDocument();
  });

  it.each([
    [500, /counterexample/i],
    [403, /Unable to load Harbor rewards/],
  ])("after a later rewards read answers %i, shows %s", async (status, shown) => {
    vi.spyOn(trialApi, "fetchTrialVerifier")
      .mockResolvedValueOnce({
        trialId: "retained-trial", reward: { counterexample: 1 }, rewardDetails: null, exceptionType: null,
      })
      .mockRejectedValue(new api.ApiRequestError(`Trial traces request failed with HTTP ${status}`, status));
    const client = createQueryClient();
    client.setQueryDefaults(["trial"], { retry: false });
    const query = trialVerifierQuery(client, "retained-trial", "dev-contributor");
    await client.fetchQuery(query);
    await client.refetchQueries({ queryKey: query.queryKey });
    render(
      <QueryClientProvider client={client}>
        <RunDataPending missing={["grade"]} trialId="retained-trial" userId="dev-contributor" />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(shown)).toBeInTheDocument();
  });

  it("names a missing grade as an expected ingestion state", () => {
    render(<RunDataPending missing={["grade"]} />);

    expect(screen.getByText("Grades awaiting ingestion")).toBeInTheDocument();
    expect(screen.getByText(/retained data is not available yet/)).toBeInTheDocument();
  });
});

describe("Codex judge effort", () => {
  it("starts at the model default when its levels lack medium, with no unset choice", () => {
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        lanes={LANES}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend="codex"
        onPickJudgeBackend={vi.fn()}
        judgeModel="gpt-5.6-sol"
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[
          {
            id: "codex",
            ...JUDGE_SOURCE_LEVELS["codex"],
            state: "live",
            models: [
              {
                slug: "gpt-5.6-sol",
                efforts: ["low", "ultra"],
                defaultEffort: "low",
              },
            ],
            label: "codex — Codex CLI",
            credentialProvider: "openai",
            credentialKinds: ["oauth_subscription", "api_key"],
            credentialRequired: true,
          },
        ]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    const effort = screen.getByRole("combobox", { name: "judge effort" });
    expect(effort).toHaveValue("low");
    expect(within(effort).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "low",
      "ultra",
    ]);
  });

  it("shows a picked level a refresh removed, disabled, instead of the default (review 2026-11-11)", () => {
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        lanes={LANES}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend="codex"
        onPickJudgeBackend={vi.fn()}
        judgeModel="gpt-5.6-sol"
        onPickJudgeModel={vi.fn()}
        judgeEffort="medium"
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[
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
        ]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    const effort = screen.getByRole("combobox", { name: "judge effort" });
    expect(effort).toHaveValue("medium");
    const stale = within(effort).getByRole("option", { name: "medium (no longer offered)" });
    expect(stale).toBeDisabled();
  });
});

describe("execution lane", () => {
  it("blocks Run while the selected lane is unavailable and says why (PR 248 review)", () => {
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="gcpbatch"
        onPickSandbox={vi.fn()}
        lanes={[LANES[0], UNAVAILABLE_GCP]}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend=""
        onPickJudgeBackend={vi.fn()}
        judgeModel=""
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    expect(screen.getByRole("button", { name: "▸ Run" })).toBeDisabled();
    expect(
      screen.getByText("runner_image_behind_contract: rebuild the runner image"),
    ).toBeVisible();
  });

  it("blocks Run while lane readiness has not loaded, instead of reading empty as ready (PR 248 r7 PRRT_...tEOD)", () => {
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        lanes={[]}
        lanesLoading={true}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend=""
        onPickJudgeBackend={vi.fn()}
        judgeModel=""
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    expect(screen.getByRole("button", { name: "▸ Run" })).toBeDisabled();
    expect(
      screen.getByText("Checking execution lane readiness…"),
    ).toBeVisible();
  });

  it("blocks Run and surfaces the query error when lane readiness fails to load", () => {
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        lanes={[]}
        lanesError={new Error("network unreachable")}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend=""
        onPickJudgeBackend={vi.fn()}
        judgeModel=""
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    expect(screen.getByRole("button", { name: "▸ Run" })).toBeDisabled();
    expect(screen.getByText("network unreachable")).toBeVisible();
  });

  it("blocks Run when a readiness refetch fails, even with a cached ready lane (229d)", () => {
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        lanes={LANES}
        lanesError={new Error("network unreachable")}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend=""
        onPickJudgeBackend={vi.fn()}
        judgeModel=""
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    expect(screen.getByRole("button", { name: "▸ Run" })).toBeDisabled();
    expect(screen.getByText("network unreachable")).toBeVisible();
  });

  it("offers every registry lane with this worker selected by default", () => {
    const onPickSandbox = vi.fn();
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={onPickSandbox}
        lanes={[LANES[0], UNAVAILABLE_GCP]}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend=""
        onPickJudgeBackend={vi.fn()}
        judgeModel=""
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    const lane = screen.getByRole("combobox", { name: "run on" });
    expect(lane).toHaveValue("docker");
    // The API's readiness travels with the option (PR 248 review): an unavailable
    // lane cannot be picked and says why.
    const gcp = within(lane).getByRole("option", { name: /GCP Batch/ });
    expect(gcp).toHaveValue("gcpbatch");
    expect(gcp).toBeDisabled();
    expect(gcp).toHaveTextContent(
      "unavailable: runner_image_behind_contract: rebuild the runner image",
    );
  });
});

describe("harness routing", () => {
  it("Harness select shows short agent names with the diagnostic in title", () => {
    const reason = "Unsupported provider: openrouter";
    const agents: readonly AgentRosterEntry[] = [
      openRouterAgent("grok-build", "vendor/model"),
      {
        ...openRouterAgent("codex", "gpt-5.6-sol"),
        state: "unavailable",
        credentialProvider: "openai",
        reason,
      },
    ];
    renderEmptyRun({ agents });

    const harness = screen.getByRole("combobox", { name: "Harness" });
    expect(
      within(harness).getByRole("option", { name: "grok-build" }),
    ).toBeEnabled();
    const codexOption = within(harness).getByRole("option", {
      name: "codex — unavailable",
    });
    expect(codexOption).toBeDisabled();
    expect(codexOption).toHaveAttribute("title", reason);
  });

  it("Model list filters by the chosen source", () => {
    const ALIAS = "sh-1a2b3c4d-qwen-model";
    const agent: AgentRosterEntry = {
      name: "goose",
      state: "available",
      credentialProvider: "anthropic",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      satisfyingCredentialSource: "byo_api_key",
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["anthropic"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
      },
      modelCatalog: {
        state: "credential_derived",
        choices: ["native/one"],
        freshness: "fresh",
        models: [
          {
            providerModelId: "native/one",
            harborModelName: "anthropic/native/one",
            displayName: "native/one",
            contextLength: null,
            inputModalities: ["text"],
            outputModalities: ["text"],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: false,
            available: true,
          },
        ],
      },
      selfHostedModels: {
        state: "gateway_proven",
        choices: [ALIAS],
        models: [
          {
            providerModelId: ALIAS,
            harborModelName: `openai/${ALIAS}`,
            displayName: "Self-hosted model",
            contextLength: null,
            inputModalities: ["text"],
            outputModalities: ["text"],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: true,
            available: true,
          },
        ],
      },
    };

    const view = renderEmptyRun({
      agents: [agent],
      target: {
        harness: "goose",
        providerModelId: "native/one",
        credentialId: agent.satisfyingCredentialId,
        credentialSource: agent.satisfyingCredentialSource,
      },
    });

    const nativeSelect = screen.getByRole("combobox", { name: "goose model" });
    expect(
      within(nativeSelect).getByRole("option", { name: /native\/one/ }),
    ).toBeInTheDocument();
    expect(
      within(nativeSelect).queryByRole("option", { name: /Self-hosted model/ }),
    ).toBeNull();

    view.rerender(
      <EmptyRun
        {...EMPTY_RUN_BASE_PROPS}
        picker={pickerOf([agent])}
        loadAgentModels={modelsFrom([agent])}
        target={{ harness: "goose", providerModelId: ALIAS, gateway: "litellm" }}
        onTargetChange={vi.fn()}
      />,
    );

    const selfHostedSelect = screen.getByRole("combobox", { name: "goose model" });
    expect(
      within(selfHostedSelect).getByRole("option", { name: /Self-hosted model/ }),
    ).toBeInTheDocument();
    expect(
      within(selfHostedSelect).queryByRole("option", { name: /native\/one/ }),
    ).toBeNull();
  });

  it("Self-hosted pick sets gateway litellm and no credentialId", async () => {
    const ALIAS = "sh-1a2b3c4d-qwen-model";
    const agent: AgentRosterEntry = {
      name: "goose",
      state: "available",
      credentialProvider: "anthropic",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      satisfyingCredentialSource: "byo_api_key",
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["anthropic"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
      },
      modelCatalog: {
        state: "credential_derived",
        choices: ["native/one"],
        freshness: "fresh",
        models: [
          {
            providerModelId: "native/one",
            harborModelName: "anthropic/native/one",
            displayName: "native/one",
            contextLength: null,
            inputModalities: ["text"],
            outputModalities: ["text"],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: false,
            available: true,
          },
        ],
      },
      selfHostedModels: {
        state: "gateway_proven",
        choices: [ALIAS],
        models: [
          {
            providerModelId: ALIAS,
            harborModelName: `openai/${ALIAS}`,
            displayName: "Self-hosted model",
            contextLength: null,
            inputModalities: ["text"],
            outputModalities: ["text"],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: true,
            available: true,
          },
        ],
      },
    };
    const onTargetChange = vi.fn();
    renderEmptyRun({
      agents: [agent],
      target: {
        harness: "goose",
        providerModelId: "native/one",
        credentialId: agent.satisfyingCredentialId,
        credentialSource: agent.satisfyingCredentialSource,
      },
      onTargetChange,
    });

    const route = screen.getByRole("combobox", { name: "goose route" });
    await userEvent.selectOptions(route, "self-hosted:unknown");

    expect(onTargetChange).toHaveBeenCalledWith({
      harness: "goose",
      providerModelId: ALIAS,
      gateway: "litellm",
    });
  });

  it("maxTargets=1 replaces the harness instead of adding a second", async () => {
    const agents = [
      openRouterAgent("goose", "vendor/model"),
      openRouterAgent("deerflow", "vendor/model"),
    ];
    const onTargetChange = vi.fn();
    renderEmptyRun({
      agents,
      target: {
        harness: "goose",
        providerModelId: "vendor/model",
        credentialId: agents[0].satisfyingCredentialId,
        credentialSource: agents[0].satisfyingCredentialSource,
      },
      onTargetChange,
    });
    const harness = screen.getByRole("combobox", { name: "Harness" });
    expect((harness as HTMLSelectElement).value).toBe("goose");

    await userEvent.selectOptions(harness, "deerflow");

    expect(onTargetChange).toHaveBeenCalledTimes(1);
    expect(onTargetChange.mock.calls[0][0]).toMatchObject({ harness: "deerflow" });
  });

  it("Judge section submits its choice unchanged", async () => {
    const onPickJudgeBackend = vi.fn();
    renderEmptyRun({
      agents: [],
      judgeSources: [
        {
          id: "codex",
          ...JUDGE_SOURCE_LEVELS["codex"],
          state: "live",
          models: [],
          label: "codex — Codex CLI",
          credentialProvider: "openai",
          credentialKinds: ["oauth_subscription", "api_key"],
          credentialRequired: true,
        },
      ],
      onPickJudgeBackend,
    });

    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    expect(onPickJudgeBackend).toHaveBeenCalledWith("codex");
  });
});

function openRouterAgent(name: string, providerModelId: string): AgentRosterEntry {
  return {
    name,
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
    satisfyingCredentialSource: "byo_api_key",
    routing: {
      classification: "shared-routing",
      routingMechanism: "resolved_model_connection",
      acceptedProviders: ["openrouter"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: `${name}-proof`,
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: [providerModelId],
      freshness: "fresh",
      models: [
        {
          providerModelId,
          harborModelName: `openrouter/${providerModelId}`,
          displayName: providerModelId,
          contextLength: null,
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: [],
          price: null,
          efforts: [],
          isFree: true,
          available: true,
        },
      ],
      providerTotal: 1,
      truncated: false,
    },
  };
}

/** Static props every direct `EmptyRun` render shares; a test overrides only
 *  what it is exercising. */
const EMPTY_RUN_BASE_PROPS = {
  sandboxProvider: "docker" as const,
  onPickSandbox: vi.fn(),
  lanes: LANES,
  judgeCredentialId: "",
  onPickJudgeCredential: vi.fn(),
  judgeBackend: "",
  onPickJudgeBackend: vi.fn(),
  judgeModel: "",
  onPickJudgeModel: vi.fn(),
  judgeEffort: "",
  onPickJudgeEffort: vi.fn(),
  judgeChoices: [],
  judgeSources: [],
  onRun: vi.fn(),
  disabled: false,
};

function renderEmptyRun({
  agents,
  target = null,
  onTargetChange = vi.fn(),
  devUserId,
  credentials,
  endpoints,
  agentsLoading,
  agentsError,
  judgeSources = [],
  onPickJudgeBackend = vi.fn(),
}: {
  agents: readonly AgentRosterEntry[];
  target?: Parameters<typeof EmptyRun>[0]["target"];
  onTargetChange?: Parameters<typeof EmptyRun>[0]["onTargetChange"];
  devUserId?: Parameters<typeof EmptyRun>[0]["devUserId"];
  credentials?: Parameters<typeof EmptyRun>[0]["credentials"];
  endpoints?: Parameters<typeof EmptyRun>[0]["endpoints"];
  agentsLoading?: Parameters<typeof EmptyRun>[0]["agentsLoading"];
  agentsError?: Parameters<typeof EmptyRun>[0]["agentsError"];
  judgeSources?: Parameters<typeof EmptyRun>[0]["judgeSources"];
  onPickJudgeBackend?: Parameters<typeof EmptyRun>[0]["onPickJudgeBackend"];
}) {
  return render(
    <EmptyRun
      {...EMPTY_RUN_BASE_PROPS}
      picker={pickerOf(agents)}
      loadAgentModels={modelsFrom(agents)}
      agentsLoading={agentsLoading}
      agentsError={agentsError}
      target={target}
      onTargetChange={onTargetChange}
      devUserId={devUserId}
      credentials={credentials}
      endpoints={endpoints}
      judgeSources={judgeSources}
      onPickJudgeBackend={onPickJudgeBackend}
    />,
  );
}

describe("gcpbatch boot disk (ticket 415)", () => {
  it("offers a boot disk size for the gcpbatch lane and reports the pick", () => {
    const onPick = vi.fn();
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="gcpbatch"
        onPickSandbox={vi.fn()}
        onPickSandboxDiskGb={onPick}
        lanes={LANES}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend="codex"
        onPickJudgeBackend={vi.fn()}
        judgeModel="gpt-5.6-sol"
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[
          {
            id: "codex",
            ...JUDGE_SOURCE_LEVELS["codex"],
            state: "live",
            models: [
              {
                slug: "gpt-5.6-sol",
                efforts: ["low", "ultra"],
                defaultEffort: "low",
              },
            ],
            label: "codex — Codex CLI",
            credentialProvider: "openai",
            credentialKinds: ["oauth_subscription", "api_key"],
            credentialRequired: true,
          },
        ]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );
    const input = screen.getByLabelText(/boot disk/i) as HTMLInputElement;
    expect(input.placeholder).toBe("50");
    // Controlled input: one change event, as the browser delivers a typed "80".
    fireEvent.change(input, { target: { value: "80" } });
    expect(onPick).toHaveBeenLastCalledWith(80);
  });

  it("hides the boot disk size on lanes that size their own storage", () => {
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        onPickSandboxDiskGb={vi.fn()}
        lanes={LANES}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend="codex"
        onPickJudgeBackend={vi.fn()}
        judgeModel="gpt-5.6-sol"
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[
          {
            id: "codex",
            ...JUDGE_SOURCE_LEVELS["codex"],
            state: "live",
            models: [
              {
                slug: "gpt-5.6-sol",
                efforts: ["low", "ultra"],
                defaultEffort: "low",
              },
            ],
            label: "codex — Codex CLI",
            credentialProvider: "openai",
            credentialKinds: ["oauth_subscription", "api_key"],
            credentialRequired: true,
          },
        ]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );
    expect(screen.queryByLabelText(/boot disk/i)).toBeNull();
  });
  it("refuses an out-of-range boot disk before the run starts (CodeRabbit, PR 392)", () => {
    render(
      <EmptyRun
        picker={pickerOf([])}
        loadAgentModels={modelsFrom([])}
        target={null}
        onTargetChange={vi.fn()}
        sandboxProvider="gcpbatch"
        onPickSandbox={vi.fn()}
        onPickSandboxDiskGb={vi.fn()}
        sandboxDiskGb={5}
        lanes={LANES}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend="codex"
        onPickJudgeBackend={vi.fn()}
        judgeModel="gpt-5.6-sol"
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[
          {
            id: "codex",
            ...JUDGE_SOURCE_LEVELS["codex"],
            state: "live",
            models: [
              {
                slug: "gpt-5.6-sol",
                efforts: ["low", "ultra"],
                defaultEffort: "low",
              },
            ],
            label: "codex — Codex CLI",
            credentialProvider: "openai",
            credentialKinds: ["oauth_subscription", "api_key"],
            credentialRequired: true,
          },
        ]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );
    expect(screen.getByText(/boot disk must be 30 to 2000 gb/i)).toBeTruthy();
    expect((screen.getByRole("button", { name: /run/i }) as HTMLButtonElement).disabled).toBe(true);
  });

});

describe("continue until budget", () => {
  /** Renders the task workbench over one accepted task. */
  function renderWorkbench(options?: {
    canRun?: boolean;
    rosterItems?: AgentRosterEntry[];
    rosterError?: Error;
    resolveJudgeCatalog?: boolean;
    credentials?: Awaited<ReturnType<typeof api.fetchCredentials>>;
  }) {
    const task: Task = {
      ...(options?.canRun ? { canRun: true } : {}),
      id: "6e1d2f30-0000-4000-8000-00000000c0de",
      org: "proximal-evals",
      name: "flash-fs",
      version: "1",
      digest: `sha256:${"b".repeat(64)}`,
      title: "Crash-proof flash filesystem",
      instruction: "Complete the task.",
      domain: "systems",
      state: "accepted",
      harborVersion: "1.3",
      contributorId: "dev-contributor",
      updatedAt: "2026-10-02T12:00:00Z",
      apps: [],
      gate: [],
      gatePassed: false,
      authorRunStatus: "not_applicable",
      provenance: "benchmark_reference",
    };
    vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
      task,
      criteria: { aggregation: "weighted_mean", criteria: [] },
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(task.id);
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    const rosterItems = options?.rosterItems ?? [];
    const roster = stubAgentRoster({ items: rosterItems, total: rosterItems.length, limit: 100, offset: 0 });
    if (options?.rosterError) roster.verdicts.mockRejectedValueOnce(options.rosterError);
    if (options?.resolveJudgeCatalog) vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    else vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
    vi.spyOn(api, "fetchCredentials").mockResolvedValue(options?.credentials ?? []);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <Workbench taskId={task.id} />
      </QueryClientProvider>,
    );
  }

  it("offers no control: the task's own task.toml decides", async () => {
    renderWorkbench();

    await screen.findAllByRole("button", { name: /run/i });
    expect(
      screen.queryByRole("checkbox", { name: "Keep agent working until time budget" }),
    ).toBeNull();
  });

  /** Stub GET /agents/catalog with one unadapted catalog entry. */
  function stubBlockedCatalog() {
    vi.spyOn(agentCatalogApi, "fetchAgentCatalog").mockResolvedValue({
      schemaVersion: 1,
      items: [
        {
          id: "handbook-openhands",
          name: "Handbook OpenHands",
          family: "handbook",
          origin: "benchmark_native",
          description: "Handbook",
          upstreamUrl: null,
          upstreamRevision: null,
          sourcePaths: [],
          license: null,
          benchmarkIds: ["handbook"],
          status: "discovered",
          blockers: ["Handbook SDK decision pending."],
          runtimeRequirements: [],
          docsPath: null,
          evidence: [],
          variants: [],
          originalUnavailable: null,
          adapterUnavailable: null,
        },
      ],
    });
  }

  it(
    "lists catalog-only harnesses as disabled unavailable options with their blocker",
    /** Render Workbench with mocked catalog entries and verify disabled unavailable options. */
    async () => {
      stubBlockedCatalog();
      renderWorkbench();

      const option = await screen.findByRole("option", { name: "handbook-openhands — unavailable" });
      expect(option).toBeDisabled();
      expect(option).toHaveAttribute("title", "Handbook SDK decision pending.");
      expect(screen.getByText(/handbook-openhands — .*Handbook SDK decision pending\./)).toBeInTheDocument();
    },
  );

  it(
    "keeps the Harness selector disabled and empty when the roster read fails even if catalog succeeds",
    /** Reject the initial Workbench roster read while catalog succeeds and check disabled selector. */
    async () => {
      stubBlockedCatalog();
      renderWorkbench({ rosterError: new Error("agent roster down") });

      expect(await screen.findByRole("alert")).toHaveTextContent("agent roster down");
      expect(screen.getByRole("combobox", { name: "Harness" })).toBeDisabled();
      expect(screen.queryByRole("option", { name: /handbook-openhands/ })).not.toBeInTheDocument();
    },
  );

  it(
    "keeps runtime harnesses selectable when the catalog request fails",
    /** Reject fetchAgentCatalog on Workbench and verify a roster harness remains selectable and launchable. */
    async () => {
      vi.spyOn(agentCatalogApi, "fetchAgentCatalog").mockRejectedValueOnce(new Error("catalog unavailable"));
      const base = openRouterAgent("aider", "vendor/model");
      const credentialId = base.satisfyingCredentialId!;
      const routed = {
        ...base,
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven" as const, choices: [] },
        modelRoutes: [{
          provider: "openrouter" as const,
          credentialId,
          credentialLabel: "Own key",
          gateway: "litellm" as const,
          catalog: { state: "gateway_proven" as const, choices: ["vendor/model"], freshness: "fresh" as const },
        }],
      };
      vi.spyOn(api, "fetchCredentialModels").mockResolvedValue({
        items: base.modelCatalog.models ?? [],
        total: 1,
        freshness: "fresh",
        liveAccountCatalog: true,
      });
      const user = userEvent.setup();
      renderWorkbench({
        canRun: true,
        rosterItems: [routed],
        resolveJudgeCatalog: true,
        credentials: [{
          id: credentialId,
          provider: "openrouter",
          kind: "api_key",
          label: "Own key",
          fingerprint: "test",
          hint: "test",
          credentialSource: "byo_api_key",
          health: "valid",
          usable: true,
          isDefault: true,
          createdAt: "2026-10-01T00:00:00Z",
        }],
      });

      const option = await screen.findByRole("option", { name: "aider" });
      expect(option).toBeEnabled();
      expect(screen.queryByText(/catalog unavailable/i)).not.toBeInTheDocument();
      const select = screen.getByRole("combobox", { name: "Harness" });
      expect(select).toBeEnabled();
      await user.selectOptions(select, "aider");
      expect(screen.getByText("vendor/model", { selector: '[data-entity-kind="model"]' })).toBeInTheDocument();
      await waitFor(() => {
        for (const button of screen.getAllByRole("button", { name: "▸ Run" })) {
          expect(button).toBeEnabled();
        }
      });
    },
  );
});
