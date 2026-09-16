import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EmptyRun } from "@/components/run-setup";
import type { AgentRosterEntry, Task } from "@/contracts";
import * as authoringApi from "@/data/authoring-client";
import * as api from "@/data/client";
import * as datasetApi from "@/data/dataset-client";
import * as runGroupsApi from "@/data/run-groups-client";

import { RunDataPending, Workbench } from "./workbench";

const navigation = vi.hoisted(() => ({ replace: vi.fn() }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: navigation.replace }),
}));

const LANES = [
  { provider: "docker", description: "this worker (docker or gke)", ready: true },
  { provider: "gcpbatch", description: "GCP Batch (private VM pair)", ready: true, sizesBootDisk: true },
  { provider: "awsbatch", description: "AWS Batch (private host pair)", ready: false, reason: "GE_AWSBATCH__ENABLED is off" },
] as const;

beforeEach(() => {
  navigation.replace.mockClear();
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([]);
  // Registry rows as the API returns them (RunGroupLaneReadinessRead).
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue({
    lanes: [
      { ...LANES[0], label: "Local Docker", supportsParallelism: false, acceptsDrafts: true, ready: true, reason: null },
      { ...LANES[1], label: "GCP Batch", supportsParallelism: false, acceptsDrafts: true, ready: true, reason: null },
      { ...LANES[2], label: "AWS Batch", supportsParallelism: true, acceptsDrafts: false, ready: false, reason: null },
    ],
  });
});

afterEach(() => vi.restoreAllMocks());

describe("workbench run actions", () => {
  it.each([true, false])("renders pretrial diagnostics with a job URL supplied: %s", async (fromUrl) => {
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
    vi.spyOn(api, "fetchAgentRoster").mockResolvedValue({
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
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );

    render(<Workbench taskId={taskId} initialJobId={fromUrl ? jobId : undefined} />, {
      wrapper: Wrapper,
    });

    expect(await screen.findByText(jobId)).toBeInTheDocument();
    expect(screen.getByText("GCP Batch")).toBeInTheDocument();
    expect(screen.getByText("pending")).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "agent" })).not.toBeInTheDocument();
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
    if (fromUrl) expect(navigation.replace).toHaveBeenCalledWith(`/tasks/${taskId}`);
    else expect(await screen.findByText("Set up a run")).toBeInTheDocument();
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
    vi.spyOn(api, "fetchAgentRoster").mockResolvedValue({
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
      await screen.findByRole("combobox", { name: "model" }),
      model,
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "agent" }),
      "aider",
    );

    const runActions = screen.getAllByRole("button", { name: "▸ Run" });
    expect(runActions).toHaveLength(2);
    expect(runActions[0]).toBeDisabled();
    expect(runActions[1]).toBeDisabled();
  });
});

describe("run ingestion", () => {
  it("names a missing grade as an expected ingestion state", () => {
    render(<RunDataPending missing={["grade"]} />);

    expect(screen.getByText("Grades awaiting ingestion")).toBeInTheDocument();
    expect(screen.getByText(/retained data is not available yet/)).toBeInTheDocument();
  });
});

describe("Codex judge effort", () => {
  it("offers an explicit override while naming the model default", () => {
    render(
      <EmptyRun
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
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
            judgeSelector: "cli_name",
            credentialRequired: true,
          },
        ]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    const effort = screen.getByRole("combobox", { name: "judge effort" });
    expect(within(effort).getByRole("option", { name: "model default: low" })).toHaveValue(
      "",
    );
    expect(within(effort).getByRole("option", { name: "ultra" })).toHaveValue(
      "ultra",
    );
  });
});

describe("execution lane", () => {
  it("blocks Run while the selected lane is unavailable and says why (PR 248 review)", () => {
    render(
      <EmptyRun
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
        sandboxProvider="awsbatch"
        onPickSandbox={vi.fn()}
        lanes={LANES}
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
    expect(screen.getByText("GE_AWSBATCH__ENABLED is off")).toBeVisible();
  });

  it("blocks Run while lane readiness has not loaded, instead of reading empty as ready (PR 248 r7 PRRT_...tEOD)", () => {
    render(
      <EmptyRun
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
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
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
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
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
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
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={onPickSandbox}
        lanes={LANES}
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
    expect(
      within(lane).getByRole("option", { name: /GCP Batch/ }),
    ).toHaveValue("gcpbatch");
    // The API's readiness travels with the option (PR 248 review): an unavailable
    // lane cannot be picked and says why.
    const aws = within(lane).getByRole("option", { name: /AWS Batch/ });
    expect(aws).toBeDisabled();
    expect(aws).toHaveTextContent("unavailable: GE_AWSBATCH__ENABLED is off");
  });
});

describe("harness routing", () => {
  it("carries a sole BYOK credential from model-first discovery into the harness pick", async () => {
    const providerModelId = "cheaperinference/acme/model";
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", "unused/model"),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [] },
      modelRoutes: [
        {
          fundingRoute: "byo_api_key",
          provider: "cheaperinference",
          credentialId,
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            freshness: "fresh",
            choices: [providerModelId],
          },
        },
      ],
    };
    const onPickAgent = vi.fn();
    renderEmptyRun({ agents: [routed], onPickAgent });

    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "model" }),
      providerModelId,
    );
    expect(screen.getByRole("option", { name: /goose/ })).toBeEnabled();

    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "agent" }),
      routed.name,
    );
    expect(onPickAgent).toHaveBeenLastCalledWith(
      routed.name,
      providerModelId,
      "litellm",
      credentialId,
    );
  });

  it("auto-selects the sole matching BYOK credential for a discovery model", async () => {
    const providerModelId = "cheaperinference/acme/model";
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", "unused/model"),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [] },
      modelRoutes: [
        {
          fundingRoute: "byo_api_key",
          provider: "cheaperinference",
          credentialId,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            freshness: "fresh",
            choices: [providerModelId],
          },
        },
      ],
    };
    const onPickModel = vi.fn();
    renderEmptyRun({
      agents: [routed],
      target: { harness: routed.name },
      onPickAgent: vi.fn(),
      onPickModel,
    });

    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "model" }),
      providerModelId,
    );

    expect(onPickModel).toHaveBeenCalledWith(
      providerModelId,
      "litellm",
      credentialId,
    );
  });

  it("leaves multiple matching BYOK credentials for an explicit funding pick", async () => {
    const providerModelId = "cheaperinference/acme/model";
    const route = (credentialId: string, credentialLabel: string) => ({
      fundingRoute: "byo_api_key" as const,
      provider: "cheaperinference" as const,
      credentialId,
      credentialLabel,
      gateway: "litellm" as const,
      catalog: {
        state: "gateway_proven" as const,
        freshness: "fresh" as const,
        choices: [providerModelId],
      },
    });
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", "unused/model"),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [] },
      modelRoutes: [
        route("d13b3791-bba3-4ba8-a328-ad21f0696510", "Team CI"),
        route("9a9e3327-38ae-451e-a486-cebc7ce60ff5", "Personal CI"),
      ],
    };
    const onPickModel = vi.fn();
    const view = renderEmptyRun({
      agents: [routed],
      target: { harness: routed.name },
      onPickAgent: vi.fn(),
      onPickModel,
    });

    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "model" }),
      providerModelId,
    );
    expect(onPickModel).toHaveBeenCalledWith(
      providerModelId,
      "litellm",
      undefined,
    );

    view.rerender(
      <EmptyRun
        agents={[routed]}
        target={{ harness: routed.name, providerModelId }}
        onPickAgent={vi.fn()}
        onPickModel={onPickModel}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        lanes={LANES}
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
    const funding = screen.getByRole("combobox", { name: "funding route" });
    expect(funding).toHaveValue("");
    expect(
      within(funding).getByRole("option", { name: "choose a credential…" }),
    ).toBeDisabled();
    expect(
      within(funding).getByRole("option", {
        name: "CheaperInference · Team CI",
      }),
    ).toBeVisible();
    expect(
      within(funding).getByRole("option", {
        name: "CheaperInference · Personal CI",
      }),
    ).toBeVisible();
  });

  it("lists native choice models and binds the sole credential that offers one (Devin, PR 379 r7)", async () => {
    const codex = ambiguousCodex();
    const onPickModel = vi.fn();
    renderEmptyRun({
      agents: [codex],
      target: { harness: "codex" },
      onPickAgent: vi.fn(),
      onPickModel,
    });

    const model = screen.getByRole("combobox", { name: "model" });
    expect(within(model).getByRole("option", { name: "gpt-6-astra" })).toBeEnabled();
    await userEvent.selectOptions(model, "gpt-6-astra");
    expect(onPickModel).toHaveBeenCalledWith("gpt-6-astra", undefined, SUB_ID);
  });

  it("offers a credential pick for a required choice and places it on the target (Devin, PR 379 r7)", async () => {
    const codex = ambiguousCodex();
    const onPickAgent = vi.fn();
    renderEmptyRun({
      agents: [codex],
      target: { harness: "codex" },
      onPickAgent,
    });

    const credential = screen.getByRole("combobox", { name: "credential" });
    expect(credential).toHaveValue("");
    expect(
      within(credential).getByRole("option", { name: "choose a credential…" }),
    ).toBeDisabled();
    await userEvent.selectOptions(credential, KEY_ID);
    expect(onPickAgent).toHaveBeenCalledWith("codex", undefined, undefined, KEY_ID);
    expect(
      within(credential).getByRole("option", {
        name: "Main Sub — OpenAI OAuth subscription",
      }),
    ).toBeVisible();
  });

  it("omits unavailable BYOK funding routes", () => {
    const providerModelId = "cheaperinference/acme/model";
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", "unused/model"),
      modelRoutes: [
        {
          fundingRoute: "byo_api_key",
          provider: "cheaperinference",
          credentialId: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            freshness: "unavailable",
            choices: [providerModelId],
          },
        },
      ],
    };
    renderEmptyRun({
      agents: [routed],
      target: { harness: routed.name, providerModelId },
      onPickAgent: vi.fn(),
    });

    expect(
      screen.queryByRole("combobox", { name: "funding route" }),
    ).toBeNull();
  });

  it("offers an explicit native or gateway route for the same Claude model", async () => {
    const model = "inclusionai/ling-3.0-flash-fin:free";
    const credentialId = "d13b3791-bba3-4ba8-a328-ad21f0696510";
    const claude: AgentRosterEntry = {
      name: "claude-code",
      state: "available",
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription", "api_key"],
      satisfyingCredentialId: credentialId,
      satisfyingCredentialSource: "byo_oauth",
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["anthropic"],
        credentialChannel: "model_connection",
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${model}`,
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "credential_derived", choices: [model] },
    };
    const onPickModel = vi.fn();
    renderEmptyRun({
      agents: [claude],
      target: {
        harness: claude.name,
        providerModelId: model,
        credentialId,
        credentialSource: "byo_oauth",
      },
      onPickAgent: vi.fn(),
      onPickModel,
    });

    const route = screen.getByRole("combobox", { name: "route" });
    expect(
      within(route).getByRole("option", { name: "Anthropic OAuth subscription" }),
    ).toBeVisible();
    expect(within(route).getByRole("option", { name: "OpenRouter · platform key" })).toBeVisible();

    await userEvent.selectOptions(route, "litellm");
    expect(onPickModel).toHaveBeenCalledWith(model, "litellm");
  });

  it("names the Codex OAuth route beside its platform-key route", async () => {
    const model = "inclusionai/ling-3.0-flash-fin:free";
    const credentialId = "0f1d3a6e-6d5c-4c0e-9a3f-2f7d4d3a9b11";
    const codex: AgentRosterEntry = {
      name: "codex",
      state: "available",
      credentialProvider: "openai",
      credentialKinds: ["oauth_subscription", "api_key"],
      satisfyingCredentialId: credentialId,
      satisfyingCredentialSource: "byo_oauth",
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["openai"],
        credentialChannel: "model_connection",
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${model}`,
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "credential_derived", choices: ["gpt-5.6-sol"] },
    };
    const onPickModel = vi.fn();
    renderEmptyRun({
      agents: [codex],
      target: {
        harness: codex.name,
        providerModelId: "gpt-5.6-sol",
        credentialId,
        credentialSource: "byo_oauth",
      },
      onPickAgent: vi.fn(),
      onPickModel,
    });

    const route = screen.getByRole("combobox", { name: "route" });
    expect(
      within(route).getByRole("option", { name: "OpenAI OAuth subscription" }),
    ).toBeVisible();
    expect(within(route).getByRole("option", { name: "OpenRouter · platform key" })).toBeVisible();
    expect(within(route).queryByRole("option", { name: "Anthropic credential" })).toBeNull();

    await userEvent.selectOptions(route, "litellm");
    expect(onPickModel).toHaveBeenCalledWith(model, "litellm");
  });

  it("lets a contributor pick an OpenRouter model before its harness", async () => {
    const user = userEvent.setup();
    const onPickAgent = vi.fn();
    const ling = "inclusionai/ling-3.0-flash-fin:free";
    const agents: readonly AgentRosterEntry[] = [
      openRouterAgent("goose", ling),
      openRouterAgent("deerflow", ling),
      {
        ...openRouterAgent("codex", "gpt-5.6-sol"),
        state: "unavailable",
        credentialProvider: "openai",
        reason: "Codex CLI has no proven OpenRouter adapter seam.",
      },
    ];

    renderEmptyRun({ agents, onPickAgent });

    await user.selectOptions(
      screen.getByRole("combobox", { name: "model" }),
      ling,
    );

    expect(screen.getByRole("option", { name: /goose/ })).toBeEnabled();
    expect(screen.getByRole("option", { name: /deerflow/ })).toBeEnabled();
    expect(screen.getByRole("option", { name: /codex.*no proven OpenRouter/ })).toBeDisabled();

    await user.selectOptions(
      screen.getByRole("combobox", { name: "agent" }),
      "deerflow",
    );
    expect(onPickAgent).toHaveBeenCalledWith("deerflow", ling);
  });

  it("shows every harness with its route and disables the exact server refusal", () => {
    const reason = "Unsupported provider: openrouter";
    const agents: readonly AgentRosterEntry[] = [
      {
        name: "grok-build",
        state: "available",
        credentialProvider: "openrouter",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
        satisfyingCredentialSource: "byo_api_key",
        routing: {
          classification: "adapter-routing",
          routingMechanism: "agent_env",
          acceptedProviders: ["openai", "openrouter"],
          modelNameSeparator: "/",
          credentialChannel: "harbor_env",
          sourceSha256: "grok-proof",
          evidenceFreshness: "fresh",
        },
        modelCatalog: { state: "runtime_default", choices: [] },
      },
      {
        name: "computer-1",
        state: "available",
        credentialProvider: "openrouter",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: "8b5d42ab-2692-4787-8f92-1bc591dff778",
        satisfyingCredentialSource: "byo_api_key",
        routing: {
          classification: "unproven",
          routingMechanism: "direct_litellm",
          acceptedProviders: ["openrouter"],
          modelNameSeparator: "/",
          credentialChannel: "model_connection",
          sourceSha256: "computer-proof",
          evidenceFreshness: "fresh",
        },
        modelCatalog: { state: "runtime_default", choices: [] },
      },
      {
        name: "codex",
        state: "unavailable",
        credentialProvider: "openai",
        credentialKinds: ["oauth_subscription", "api_key"],
        reason,
        routing: {
          classification: "subscription-cli",
          routingMechanism: "external_cli",
          acceptedProviders: ["openai"],
          modelNameSeparator: "/",
          credentialChannel: "model_connection",
          sourceSha256: "codex-proof",
          evidenceFreshness: "fresh",
        },
        modelCatalog: { state: "runtime_default", choices: [] },
      },
    ];

    render(
      <EmptyRun
        agents={agents}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        lanes={LANES}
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

    expect(
      screen.getByRole("option", {
        name: "grok-build — source accepts openai, openrouter; smoke unproven · adapter routing · agent env",
      }),
    ).toBeEnabled();
    expect(
      screen.getByRole("option", {
        name: "computer-1 — source accepts openrouter; smoke unproven · unproven · direct LiteLLM",
      }),
    ).toBeEnabled();
    expect(
      screen.getByRole("option", {
        name: new RegExp(`codex.*subscription CLI.*external cli.*${reason}`),
      }),
    ).toBeDisabled();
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

const SUB_ID = "44444444-4444-4444-8444-444444444444";
const KEY_ID = "55555555-5555-4555-8555-555555555555";

/** Codex with two usable OpenAI credentials and no default: the agent-level
 *  catalog is empty and each choice carries its own models (PR 379). */
function ambiguousCodex(): AgentRosterEntry {
  const model = (providerModelId: string) => ({
    providerModelId,
    harborModelName: `openai/${providerModelId}`,
    displayName: providerModelId,
    contextLength: null,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    efforts: [],
    isFree: false,
    available: true,
  });
  return {
    name: "codex",
    state: "available",
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription", "api_key"],
    credentialChoiceRequired: true,
    routing: {
      classification: "subscription-cli",
      routingMechanism: "external_cli",
      acceptedProviders: ["openai"],
      credentialChannel: "model_connection",
      gatewaySmokeProven: false,
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "runtime_default", choices: [] },
    credentialChoices: [
      {
        credentialId: SUB_ID,
        kind: "oauth_subscription",
        source: "byo_oauth",
        label: "Main Sub",
        preferred: false,
        modelCatalog: {
          state: "credential_derived",
          choices: ["openai/gpt-6-astra"],
          freshness: "fresh",
          models: [model("gpt-6-astra")],
        },
      },
      {
        credentialId: KEY_ID,
        kind: "api_key",
        source: "byo_api_key",
        label: "openai_api_key",
        preferred: false,
        modelCatalog: {
          state: "credential_derived",
          choices: ["openai/gpt-6-key"],
          freshness: "fresh",
          models: [model("gpt-6-key")],
        },
      },
    ],
  };
}

function renderEmptyRun({
  agents,
  onPickAgent,
  target = null,
  onPickModel = vi.fn(),
}: {
  agents: readonly AgentRosterEntry[];
  onPickAgent: Parameters<typeof EmptyRun>[0]["onPickAgent"];
  target?: Parameters<typeof EmptyRun>[0]["target"];
  onPickModel?: Parameters<typeof EmptyRun>[0]["onPickModel"];
}) {
  return render(
    <EmptyRun
      agents={agents}
      target={target}
      onPickAgent={onPickAgent}
      onPickModel={onPickModel}
      sandboxProvider="docker"
      onPickSandbox={vi.fn()}
      lanes={LANES}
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
}

describe("gcpbatch boot disk (ticket 415)", () => {
  it("offers a boot disk size for the gcpbatch lane and reports the pick", () => {
    const onPick = vi.fn();
    render(
      <EmptyRun
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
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
            judgeSelector: "cli_name",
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
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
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
            judgeSelector: "cli_name",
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
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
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
            judgeSelector: "cli_name",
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
