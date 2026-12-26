import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, Credential, RunTargetSelection } from "@/contracts";

import {
  resolveRunTargetRefusal,
  resolveRunTargets,
  runTargetRefusal,
  selectAvailableTargets,
  useRunSetupController,
} from "@/components/run-setup";
import * as api from "@/data/client";
import aiderTwoKeysRow from "@/data/__fixtures__/aider-two-openrouter-keys-row.json";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as hooks from "@/data/hooks";
import {
  judgeEnvironment,
  selectPreferredCredential,
  startConfiguredRun,
} from "@/data/run-setup";

import { showAuthorRunStatus } from "./workbench";

afterEach(() => vi.restoreAllMocks());

describe("authored run status", () => {
  it("hides the not-applicable sentinel while retaining real run states", () => {
    expect(showAuthorRunStatus("not_applicable")).toBe(false);
    expect(showAuthorRunStatus("not_run")).toBe(true);
    expect(showAuthorRunStatus("running")).toBe(true);
    expect(showAuthorRunStatus("failed")).toBe(true);
    expect(showAuthorRunStatus("completed")).toBe(true);
  });
});

describe("judgeEnvironment", () => {
  it("adds a level only under the selector the judge row names", () => {
    expect(judgeEnvironment("codex", "gpt-5.6-sol")).toEqual({
      REWARDKIT_JUDGE: "codex",
      REWARDKIT_MODEL: "gpt-5.6-sol",
    });
    expect(
      judgeEnvironment("codex", "gpt-5.6-sol", undefined, {
        selector: "CODEX_MODEL_EFFORT",
        value: "ultra",
      }),
    ).toEqual({
      REWARDKIT_JUDGE: "codex",
      REWARDKIT_MODEL: "gpt-5.6-sol",
      CODEX_MODEL_EFFORT: "ultra",
    });
  });
});

describe("platform gateway launch", () => {
  it("preserves a CheaperInference BYOK credential through LiteLLM", () => {
    const model = "cheaperinference/acme/model";
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    const start = vi.fn().mockResolvedValue({});
    const goose: AgentRosterEntry = {
      name: "goose",
      state: "available",
      credentialKinds: [],
      routing: {
        classification: "shared-routing",
        routingMechanism: "resolved_model_connection",
        acceptedProviders: ["openai"],
        credentialChannel: "model_connection",
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/acme/platform",
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "gateway_proven", choices: ["acme/platform"] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId,
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: [model],
            freshness: "fresh",
          },
        },
      ],
    };

    startConfiguredRun({
      roster: [goose],
      selectedTargets: [
        {
          harness: "goose",
          providerModelId: model,
          gateway: "litellm",
          credentialId,
          credentialSource: "byo_api_key",
        },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
      start,
    });

    expect(start).toHaveBeenCalledWith(
      expect.objectContaining({ gateway: "litellm", credentialId }),
    );
  });
  it("carries a named gcpbatch boot disk to the launch request (ticket 415)", () => {
    const model = "cheaperinference/acme/model";
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    const start = vi.fn().mockResolvedValue({});
    const goose: AgentRosterEntry = {
      name: "goose",
      state: "available",
      credentialKinds: [],
      routing: {
        classification: "shared-routing",
        routingMechanism: "resolved_model_connection",
        acceptedProviders: ["openai"],
        credentialChannel: "model_connection",
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/acme/platform",
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "gateway_proven", choices: ["acme/platform"] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId,
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: [model],
            freshness: "fresh",
          },
        },
      ],
    };

    startConfiguredRun({
      roster: [goose],
      selectedTargets: [
        {
          harness: "goose",
          providerModelId: model,
          gateway: "litellm",
          credentialId,
          credentialSource: "byo_api_key",
        },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "gcpbatch",
      sandboxDiskGb: 80,
      start,
    });

    expect(start).toHaveBeenCalledWith(
      expect.objectContaining({ sandbox: "gcpbatch", sandboxDiskGb: 80 }),
    );
  });

  it("carries launch options on a single OpenRouter-routed exact target (PR 388 walkthrough)", () => {
    const credentialId = "66666666-6666-4666-8666-666666666666";
    const start = vi.fn().mockResolvedValue({});
    const junie: AgentRosterEntry = {
      name: "junie",
      state: "available",
      credentialProvider: "openrouter",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: credentialId,
      satisfyingCredentialSource: "byo_api_key",
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["openrouter"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
      },
      modelCatalog: {
        state: "credential_derived",
        choices: ["openai/gpt-4.1"],
        freshness: "fresh",
        models: [
          {
            providerModelId: "openai/gpt-4.1",
            harborModelName: "openrouter/openai/gpt-4.1",
            displayName: "GPT-4.1",
            contextLength: 1_000_000,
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
      launchOptions: [
        { name: "timeout_ms", kind: "int", choices: [], source: "cli_flag" },
        { name: "output_format", kind: "enum", choices: ["text", "json"], source: "cli_flag" },
      ],
    };

    startConfiguredRun({
      roster: [junie],
      selectedTargets: [
        {
          harness: "junie",
          providerModelId: "openai/gpt-4.1",
          credentialId,
          credentialSource: "byo_api_key",
          options: { timeout_ms: 5000, output_format: "json" },
        },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
      start,
    });

    expect(start).toHaveBeenCalledWith(
      expect.objectContaining({
        selection: [expect.objectContaining({ harness: "junie" })],
        credentialId,
        agentOptions: { timeout_ms: 5000, output_format: "json" },
      }),
    );
  });

  it("turns retained exact-route proof into an explicit credentialless gateway request", () => {
    const model = "inclusionai/ling-3.0-flash-fin:free";
    const start = vi.fn().mockResolvedValue({});
    const goose: AgentRosterEntry = {
      name: "goose",
      state: "available",
      credentialKinds: [],
      routing: {
        classification: "shared-routing",
        routingMechanism: "resolved_model_connection",
        acceptedProviders: ["anthropic", "openai"],
        modelNameSeparator: "/",
        credentialChannel: "model_connection",
        sourceSha256: "proof",
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${model}`,
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "gateway_proven", choices: [model] },
    };

    startConfiguredRun({
      roster: [goose],
      selectedTargets: [
        { harness: "goose", providerModelId: model, gateway: "litellm" },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
      start,
    });

    expect(start).toHaveBeenCalledWith({
      selection: [
        { harness: "goose", providerModelId: model, gateway: "litellm" },
      ],
      judgeCredentialId: undefined,
      env: undefined,
      sandbox: "docker",
      gateway: "litellm",
    });
  });

  it("keeps Claude OAuth optional when its gateway route is selected", () => {
    const model = "inclusionai/ling-3.0-flash-fin:free";
    const credentialId = "d13b3791-bba3-4ba8-a328-ad21f0696510";
    const start = vi.fn().mockResolvedValue({});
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
        modelNameSeparator: "/",
        credentialChannel: "model_connection",
        sourceSha256: "proof",
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${model}`,
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "credential_derived", choices: [model] },
    };

    startConfiguredRun({
      roster: [claude],
      selectedTargets: [
        { harness: "claude-code", providerModelId: model, gateway: "litellm" },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
      start,
    });

    expect(start).toHaveBeenCalledWith({
      selection: [
        { harness: "claude-code", providerModelId: model, gateway: "litellm" },
      ],
      judgeCredentialId: undefined,
      env: undefined,
      sandbox: "docker",
      gateway: "litellm",
    });

    start.mockClear();
    startConfiguredRun({
      roster: [claude],
      selectedTargets: [
        {
          harness: "claude-code",
          providerModelId: model,
          credentialId,
          credentialSource: "byo_oauth",
        },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
      start,
    });

    expect(start).toHaveBeenCalledWith({
      selection: "claude-code",
      model,
      credentialId,
      judgeCredentialId: undefined,
      env: undefined,
      sandbox: "docker",
    });
  });
});

describe("shared run setup judge gating", () => {
  it("waits for the judge catalog before task launch", async () => {
    const agent = liveAgent("aider");
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue("task-id");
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
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([runCredential()]);
    const start = vi.spyOn(api, "startRun");
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => useRunSetupController("task-id", "dev-contributor"),
      { wrapper },
    );

    await waitFor(() => expect(result.current.picker.agents).toHaveLength(1));
    act(() => {
      result.current.setTarget({
        harness: "aider",
        providerModelId: agent.modelCatalog.choices[0],
        credentialId: agent.satisfyingCredentialId,
        credentialSource: agent.satisfyingCredentialSource,
      });
    });
    // The target is judged once its full row has been read.
    await waitFor(() => expect(result.current.roster).toHaveLength(1));

    expect(result.current.targetRefusal).toBe(
      "Wait for the judge catalog to load.",
    );
    act(() => result.current.start());
    expect(start).not.toHaveBeenCalled();
  });

  it("treats a vault that has not answered yet as no snapshot, not an empty one (PR 346 CI)", async () => {
    const agent = liveAgent("aider");
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue("task-id");
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({
      items: [agent],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => {}));
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([runCredential()]);
    const realUseVault = hooks.useVault;
    // The idle-pending window React Query exposes before a fetch starts:
    // not loading, no error, no rows yet. CI hit it; the refusal read
    // "The selected credential is no longer available." for a live one.
    vi.spyOn(hooks, "useVault").mockImplementation((id) => {
      const vault = realUseVault(id);
      return {
        ...vault,
        isLoading: false,
        resources: { ...vault.resources, credentials: undefined },
      };
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => useRunSetupController("task-id", "dev-contributor"),
      { wrapper },
    );

    await waitFor(() => expect(result.current.picker.agents).toHaveLength(1));
    act(() => {
      result.current.setTarget({
        harness: "aider",
        providerModelId: agent.modelCatalog.choices[0],
        credentialId: agent.satisfyingCredentialId,
        credentialSource: agent.satisfyingCredentialSource,
      });
    });
    // The target is judged once its full row has been read.
    await waitFor(() => expect(result.current.roster).toHaveLength(1));

    expect(result.current.targetRefusal).toBe(
      "Wait for the judge catalog to load.",
    );
  });

  it("keeps validating against cached vault rows after a refetch error (Codex, PR 346)", async () => {
    const agent = liveAgent("aider", "9a9e3327-38ae-451e-a486-cebc7ce60ff5");
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue("task-id");
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({
      items: [agent],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([runCredential()]);
    const realUseVault = hooks.useVault;
    // A successful snapshot (one row, not the target's) followed by a failed
    // background refetch: TanStack keeps the rows, and so must the refusal.
    vi.spyOn(hooks, "useVault").mockImplementation((id) => {
      const vault = realUseVault(id);
      return {
        ...vault,
        isLoading: false,
        error: new Error("refetch failed"),
        resources: { ...vault.resources, credentials: [runCredential()] },
      };
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => useRunSetupController("task-id", "dev-contributor"),
      { wrapper },
    );

    await waitFor(() => expect(result.current.picker.agents).toHaveLength(1));
    act(() => {
      result.current.setTarget({
        harness: "aider",
        providerModelId: agent.modelCatalog.choices[0],
        credentialId: agent.satisfyingCredentialId,
        credentialSource: agent.satisfyingCredentialSource,
      });
    });
    // The target is judged once its full row has been read.
    await waitFor(() => expect(result.current.roster).toHaveLength(1));

    expect(result.current.targetRefusal).toBe(
      "The selected credential is no longer available.",
    );
  });

  it("refuses a selected judge without a usable credential before task launch", async () => {
    const agent = liveAgent("aider");
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue("task-id");
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({
      items: [agent],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([
      {
        id: "codex",
        state: "static",
        models: [{ slug: "judge/model", efforts: [] }],
        label: "Codex",
        credentialProvider: "openai",
        credentialKinds: ["oauth_subscription", "api_key"],
        credentialRequired: true,
      },
    ]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([runCredential()]);
    const start = vi.spyOn(api, "startRun");
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => useRunSetupController("task-id", "dev-contributor"),
      { wrapper },
    );

    await waitFor(() => expect(result.current.picker.agents).toHaveLength(1));
    act(() => {
      result.current.setTarget({
        harness: "aider",
        providerModelId: agent.modelCatalog.choices[0],
        credentialId: agent.satisfyingCredentialId,
        credentialSource: agent.satisfyingCredentialSource,
      });
      result.current.pickJudgeBackend("codex");
      result.current.pickJudgeModel("judge/model");
    });
    // The target is judged once its full row has been read.
    await waitFor(() => expect(result.current.roster).toHaveLength(1));

    expect(result.current.targetRefusal).toBe("Choose a judge credential.");
    act(() => result.current.start());
    expect(start).not.toHaveBeenCalled();
  });
});

describe("a target judged before its full row arrives", () => {
  const credential = aiderTwoKeysRow.credential_choices[0]!;
  // The list read's aider row: `_deferred_catalog` placeholders (services/agents.py).
  const placeholder = { state: aiderTwoKeysRow.model_catalog.state, choices: [] };
  const deferredAider = {
    ...aiderTwoKeysRow,
    model_catalog: placeholder,
    credential_choices: aiderTwoKeysRow.credential_choices.map((choice) => ({
      ...choice,
      model_catalog: placeholder,
    })),
  };

  function serveAgents(full: () => Promise<Response>) {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const query = new URL(url, "http://api.test");
        if (!query.pathname.endsWith("/agents")) return Response.json({}, { status: 404 });
        if (query.searchParams.get("agent")) return full();
        return Response.json({
          items: [deferredAider],
          total: 1,
          limit: 500,
          offset: 0,
          models_deferred: true,
        });
      }),
    );
  }

  async function chooseAider() {
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue("task-id");
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => useRunSetupController("task-id", "dev-contributor"),
      { wrapper },
    );
    await waitFor(() => expect(result.current.agentsLoading).toBe(false));
    act(() => {
      result.current.setTarget({
        harness: "aider",
        providerModelId: "openai/gpt-4.1",
        credentialId: credential.credential_id,
        credentialSource: "byo_api_key",
      });
    });
    return result;
  }

  it("says the target is loading instead of calling its model delisted", async () => {
    serveAgents(() => new Promise<Response>(() => undefined));
    const result = await chooseAider();

    await waitFor(() =>
      expect(result.current.targetRefusal).toBe("Loading aider's models…"),
    );
    expect(result.current.selectedTargets).toEqual([]);
  });

  it("names the failed read as the target's refusal", async () => {
    serveAgents(async () => Response.json({ detail: "catalog outage" }, { status: 503 }));
    const result = await chooseAider();

    await waitFor(() =>
      expect(result.current.targetRefusal).toBe("aider: catalog outage"),
    );
  });
});

describe("studio load gating (ticket 421)", () => {
  it("does not block Run while a self-hosted pick's Studio model is not loaded, and notices it (423)", async () => {
    const alias = "sh-1a2b3c4d-qwen-model";
    const agent: AgentRosterEntry = {
      name: "goose",
      state: "available",
      credentialKinds: [],
      routing: {
        classification: "shared-routing",
        acceptedProviders: [],
        credentialChannel: "harbor_env",
        gatewaySmokeProven: false,
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "gateway_proven", choices: [] },
      selfHostedModels: {
        state: "gateway_proven",
        choices: [alias],
        models: [
          {
            providerModelId: alias,
            harborModelName: `openai/${alias}`,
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
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue("task-id");
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({
      items: [agent],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "fetchEndpoints").mockResolvedValue([
      {
        id: "1a2b3c4d-0000-4000-8000-000000000001",
        label: "workstation",
        access: "relay",
        hasUpstreamKey: true,
        anthropicDialect: true,
        status: "connected",
        createdAt: "2026-09-02T10:00:00Z",
        models: [
          {
            modelId: "qwen/model",
            displayName: "Self-hosted model",
            gatewayAlias: alias,
            harborModelName: `openai/${alias}`,
            supportsTools: null,
            supportsVision: null,
            supportsReasoning: null,
            contextLength: null,
            loaded: false,
            modelFormat: "gguf",
            quantization: null,
            declaredQuantization: null,
            quantizationSource: "probed",
            trainingContextLength: null,
            parameterCount: null,
            sizeBytes: null,
            parallelSlots: 1,
            speculativeDecoding: false,
            serverBuild: null,
            judgeCertified: false,
            seenAt: "2026-09-02T10:00:00Z",
            loadOptions: {
              nativeContextLength: null,
              contextLength: null,
              parallelSlots: 1,
              ggufVariant: null,
              speculativeDecoding: false,
              serverBuild: null,
            },
          },
        ],
      },
    ]);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => useRunSetupController("task-id", "dev-contributor"),
      { wrapper },
    );

    await waitFor(() => expect(result.current.picker.agents).toHaveLength(1));
    act(() => {
      result.current.setTarget({
        harness: "goose",
        providerModelId: alias,
        gateway: "litellm",
      });
    });
    // The target is judged once its full row has been read.
    await waitFor(() => expect(result.current.roster).toHaveLength(1));

    await waitFor(() => expect(result.current.targetRefusal).toBeNull());
    expect(result.current.targetStudioLoadNotices).toEqual([
      {
        gatewayAlias: alias,
        modelLabel: "Self-hosted model",
        endpointLabel: "workstation",
        swapsOutLabel: null,
      },
    ]);
  });

  it("names a failed endpoint query instead of checking forever (Codex, PR 421 r1)", async () => {
    const alias = "sh-1a2b3c4d-qwen-model";
    const agent: AgentRosterEntry = {
      name: "goose",
      state: "available",
      credentialKinds: [],
      routing: {
        classification: "shared-routing",
        acceptedProviders: [],
        credentialChannel: "harbor_env",
        gatewaySmokeProven: false,
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "gateway_proven", choices: [] },
      selfHostedModels: {
        state: "gateway_proven",
        choices: [alias],
        models: [
          {
            providerModelId: alias,
            harborModelName: `openai/${alias}`,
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
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue("task-id");
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    stubAgentRoster({
      items: [agent],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "fetchEndpoints").mockRejectedValue(new Error("endpoints down"));
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => useRunSetupController("task-id", "dev-contributor"),
      { wrapper },
    );

    await waitFor(() => expect(result.current.picker.agents).toHaveLength(1));
    act(() => {
      result.current.setTarget({
        harness: "goose",
        providerModelId: alias,
        gateway: "litellm",
      });
    });
    // The target is judged once its full row has been read.
    await waitFor(() => expect(result.current.roster).toHaveLength(1));

    await waitFor(() =>
      expect(result.current.targetRefusal).toMatch(/could not be loaded.*endpoints down/),
    );
  });
});

function credential(id: string, isDefault: boolean): Credential {
  return {
    id,
    provider: "openai",
    kind: "oauth_subscription",
    label: id,
    fingerprint: id,
    hint: "auth.json",
    credentialSource: "byo_oauth",
    health: "valid",
    usable: true,
    isDefault,
    createdAt: "2026-08-27T12:00:00Z",
  };
}

describe("credential defaults", () => {
  it("uses a designated default before the sole-match fallback", () => {
    const first = credential("first", false);
    const chosen = credential("chosen", true);

    expect(selectPreferredCredential([first, chosen])).toBe(chosen);
    expect(selectPreferredCredential([first])).toBe(first);
    expect(selectPreferredCredential([first, credential("second", false)])).toBe(
      undefined,
    );
  });
});

const CREDENTIAL_ID = "d13b3791-bba3-4ba8-a328-ad21f0696510";

function runCredential(): Credential {
  return {
    id: CREDENTIAL_ID,
    provider: "openrouter",
    kind: "api_key",
    label: "run credential",
    fingerprint: CREDENTIAL_ID,
    hint: "sk-or-…live",
    credentialSource: "byo_api_key",
    health: "valid",
    usable: true,
    isDefault: true,
    createdAt: "2026-08-27T12:00:00Z",
  };
}

const SHARED_ROUTING = {
  classification: "shared-routing" as const,
  acceptedProviders: ["openrouter"],
  modelNameSeparator: "/",
  credentialChannel: "model_connection" as const,
  sourceSha256: "fixture-proof",
  evidenceFreshness: "fresh" as const,
};

function liveAgent(name: string, credentialId = CREDENTIAL_ID): AgentRosterEntry {
  return {
    name,
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: credentialId,
    satisfyingCredentialSource: "byo_api_key",
    routing: SHARED_ROUTING,
    modelCatalog: {
      state: "credential_derived",
      choices: ["vendor/model"],
      freshness: "fresh",
      models: [
        {
          providerModelId: "vendor/model",
          harborModelName: "openrouter/vendor/model",
          displayName: "Server model",
          contextLength: 32_000,
          efforts: [],
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: [],
          price: {
            inputUsdPerToken: "0",
            outputUsdPerToken: "0",
            requestUsd: null,
            imageUsd: null,
            webSearchUsd: null,
            internalReasoningUsd: null,
            inputCacheReadUsdPerToken: null,
            inputCacheWriteUsdPerToken: null,
            currency: "USD",
            tokenUnit: "token",
            requestUnit: "request",
            imageUnit: "image",
            observedAt: "2026-08-24T12:00:00Z",
          },
          isFree: true,
          available: true,
        },
      ],
      observedAt: "2026-08-24T12:00:00Z",
      freshUntil: "2026-08-24T12:05:00Z",
      staleUntil: "2026-08-24T12:30:00Z",
      providerTotal: 1,
      truncated: false,
    },
  };
}

function runtimeDefaultAgent(
  name: string,
  credentialId = CREDENTIAL_ID,
): AgentRosterEntry {
  return {
    name,
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: credentialId,
    satisfyingCredentialSource: "byo_api_key",
    routing: SHARED_ROUTING,
    modelCatalog: { state: "runtime_default", choices: [] },
  };
}

function staleAgent(name: string): AgentRosterEntry {
  const fresh = liveAgent(name);
  return {
    ...fresh,
    modelCatalog: {
      ...fresh.modelCatalog,
      freshness: "stale",
      reason: "cache_expired",
      choices: [],
      models: fresh.modelCatalog.models?.map((item) => ({
        ...item,
        available: false,
        availabilityReason: "cache_expired" as const,
      })),
    },
  };
}

const target: RunTargetSelection = {
  harness: "aider",
  providerModelId: "vendor/model",
  credentialId: CREDENTIAL_ID,
  credentialSource: "byo_api_key",
};

const runtimeDefaultTarget: RunTargetSelection = {
  // Gate probes are never run targets.
  harness: "goose",
  credentialId: CREDENTIAL_ID,
  credentialSource: "byo_api_key",
};

describe("selectAvailableTargets", () => {
  it("starts from the first fresh server model and preserves explicit target order", () => {
    const roster = [liveAgent("aider"), liveAgent("goose")];
    expect(selectAvailableTargets(roster, [])).toEqual([target]);

    const ordered = [
      { ...target, harness: "goose" },
      target,
    ];
    expect(selectAvailableTargets(roster, ordered)).toEqual(ordered);
  });

  it("invalidates a selected model when a roster refresh marks it stale", () => {
    const fresh = liveAgent("aider");
    const stale: AgentRosterEntry = {
      ...fresh,
      modelCatalog: {
        ...fresh.modelCatalog,
        freshness: "stale",
        reason: "cache_expired",
        choices: [],
        models: fresh.modelCatalog.models?.map((item) => ({
          ...item,
          available: false,
          availabilityReason: "cache_expired" as const,
        })),
      },
    };

    expect(selectAvailableTargets([stale], [target])).toEqual([]);
    expect(runTargetRefusal([stale], [target])).toBe(
      "The cached catalog expired before it could refresh.",
    );
  });

  // Catalog health errors take precedence over model-selection errors.
  it("names the stale-catalog reason before demanding a model pick", () => {
    const unpicked: RunTargetSelection = {
      harness: "aider",
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    expect(runTargetRefusal([staleAgent("aider")], [unpicked])).toBe(
      "The cached catalog expired before it could refresh.",
    );
  });

  it("refuses a fresh catalog with no available models by reason, not a pick demand", () => {
    const fresh = liveAgent("aider");
    const exhausted: AgentRosterEntry = {
      ...fresh,
      modelCatalog: {
        ...fresh.modelCatalog,
        models: fresh.modelCatalog.models?.map((item) => ({
          ...item,
          available: false,
          availabilityReason: "provider_rate_limited" as const,
        })),
      },
    };
    const unpicked: RunTargetSelection = {
      harness: "aider",
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    expect(runTargetRefusal([exhausted], [unpicked])).toBe(
      "provider_rate_limited",
    );
  });

  it("refuses a mixed satisfying credential before the run action", () => {
    const mixed = [
      target,
      {
        ...target,
        harness: "goose",
        credentialId: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
      },
    ];
    const roster = [
      liveAgent("aider"),
      liveAgent("goose", "9a9e3327-38ae-451e-a486-cebc7ce60ff5"),
    ];

    expect(selectAvailableTargets(roster, mixed)).toEqual([]);
    expect(runTargetRefusal(roster, mixed)).toMatch(/one credential/);
  });

  it("refuses multiple legacy targets rather than silently dropping one", () => {
    const roster: readonly AgentRosterEntry[] = [
      {
        name: "codex",
        state: "available",
        credentialProvider: "openai",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: CREDENTIAL_ID,
        satisfyingCredentialSource: "byo_api_key",
        routing: SHARED_ROUTING,
        modelCatalog: { state: "runtime_default", choices: [] },
      },
      {
        name: "qwen-coder",
        state: "available",
        credentialProvider: "openai",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: CREDENTIAL_ID,
        satisfyingCredentialSource: "byo_api_key",
        routing: SHARED_ROUTING,
        modelCatalog: { state: "runtime_default", choices: [] },
      },
    ];
    const legacyTargets = [
      { harness: "codex", credentialId: CREDENTIAL_ID },
      { harness: "qwen-coder", credentialId: CREDENTIAL_ID },
    ];

    expect(selectAvailableTargets(roster, legacyTargets)).toEqual([]);
    expect(runTargetRefusal(roster, legacyTargets)).toMatch(/live server models/);
  });

  // Subscription CLI catalogs are not OpenRouter routes.
  it("refuses ordered runs that include a CLI-catalog harness", () => {
    const cli: AgentRosterEntry = {
      ...liveAgent("codex"),
      credentialProvider: "openai",
      routing: {
        ...SHARED_ROUTING,
        classification: "subscription-cli",
        acceptedProviders: ["openai"],
      },
    };
    const ordered = [target, { ...target, harness: "codex" }];

    expect(runTargetRefusal([liveAgent("aider"), cli], ordered)).toMatch(
      /live server models/,
    );
  });

  it("preserves the legacy single-agent runtime-default path", () => {
    const roster: readonly AgentRosterEntry[] = [
      {
        name: "codex",
        state: "available",
        credentialProvider: "openai",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: CREDENTIAL_ID,
        satisfyingCredentialSource: "byo_api_key",
        routing: SHARED_ROUTING,
        modelCatalog: { state: "runtime_default", choices: [] },
      },
    ];

    expect(selectAvailableTargets(roster, [])).toEqual([
      {
        harness: "codex",
        credentialId: CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      },
    ]);
  });

  it("derives a live-catalog harness ahead of an earlier agent with no server models", () => {
    const roster = [runtimeDefaultAgent("oracle"), liveAgent("aider")];

    expect(selectAvailableTargets(roster, [])).toEqual([target]);
  });

  it("falls back to the first available agent when no live catalog is selectable", () => {
    const roster = [runtimeDefaultAgent("goose"), staleAgent("aider")];

    expect(selectAvailableTargets(roster, [])).toEqual([runtimeDefaultTarget]);
  });

  it("never falls back to a gate probe", () => {
    // Gate probes cannot become implicit run targets.
    const roster = [runtimeDefaultAgent("oracle"), runtimeDefaultAgent("goose")];

    expect(selectAvailableTargets(roster, [])).toEqual([runtimeDefaultTarget]);
  });

  it("refuses a target list that mixes live and runtime-default harnesses", () => {
    const roster = [liveAgent("aider"), runtimeDefaultAgent("goose")];
    const mixed = [target, runtimeDefaultTarget];

    expect(selectAvailableTargets(roster, mixed)).toEqual([]);
    expect(runTargetRefusal(roster, mixed)).toMatch(/live server models/);
  });
});

describe("resolveRunTargets", () => {
  it("never derives a default — an unset selection is empty", () => {
    // An unset selection never derives a default.
    const roster = [runtimeDefaultAgent("oracle"), liveAgent("aider")];

    expect(resolveRunTargets(roster, null)).toEqual([]);
    expect(resolveRunTargets(roster, [])).toEqual([]);
    expect(resolveRunTargets(roster, [target])).toEqual([target]);
  });

  it("keeps an emptied target list empty instead of re-deriving the default", () => {
    const roster = [liveAgent("aider"), liveAgent("goose")];

    expect(resolveRunTargets(roster, [])).toEqual([]);
  });

  it("retains a live gateway target outside the native model catalog", () => {
    const agent = liveAgent("aider");
    const gatewayTarget: RunTargetSelection = {
      harness: "aider",
      providerModelId: "provider/gateway-only",
      gateway: "litellm",
    };
    const roster: readonly AgentRosterEntry[] = [
      {
        ...agent,
        gatewayModels: {
          state: "gateway_proven",
          choices: ["provider/gateway-only"],
          freshness: "fresh",
        },
      },
    ];

    expect(resolveRunTargets(roster, [gatewayTarget])).toEqual([gatewayTarget]);
  });

  it("refuses to start on an emptied target list and says why", () => {
    const roster = [liveAgent("aider")];

    expect(resolveRunTargetRefusal(roster, null)).toBeNull();
    expect(resolveRunTargetRefusal(roster, [])).toMatch(/at least one harness/);
    expect(resolveRunTargetRefusal(roster, [target])).toBeNull();
  });
});

describe("required credential choice launch (Devin, PR 379 r7)", () => {
  it("submits the Harbor model name from the picked choice's catalog, not the empty agent one", () => {
    const credentialId = "55555555-5555-4555-8555-555555555555";
    const start = vi.fn().mockResolvedValue({});
    const codex: AgentRosterEntry = {
      name: "codex",
      state: "available",
      credentialProvider: "openai",
      credentialKinds: ["api_key"],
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
          credentialId,
          kind: "api_key",
          source: "byo_api_key",
          label: "openai_api_key",
          preferred: false,
          modelCatalog: {
            state: "credential_derived",
            choices: ["openai/gpt-6"],
            freshness: "fresh",
            models: [
              {
                providerModelId: "gpt-6",
                harborModelName: "openai/gpt-6",
                displayName: "GPT-6",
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
        },
      ],
    };

    startConfiguredRun({
      roster: [codex],
      selectedTargets: [
        {
          harness: "codex",
          providerModelId: "gpt-6",
          credentialId,
          credentialSource: "byo_api_key",
        },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
      start,
    });

    expect(start).toHaveBeenCalledWith(
      expect.objectContaining({
        selection: "codex",
        model: "openai/gpt-6",
        credentialId,
      }),
    );
  });

  it("keeps a picked native choice native when the gateway offers the same model (Devin, PR 379 r8)", () => {
    const credentialId = "55555555-5555-4555-8555-555555555555";
    const start = vi.fn().mockResolvedValue({});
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
    const codex: AgentRosterEntry = {
      name: "codex",
      state: "available",
      credentialProvider: "openai",
      credentialKinds: ["api_key"],
      credentialChoiceRequired: true,
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["openai"],
        credentialChannel: "model_connection",
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/openai/gpt-6",
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "runtime_default", choices: [] },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [model("gpt-6")],
      },
      credentialChoices: [
        {
          credentialId,
          kind: "api_key",
          source: "byo_api_key",
          label: "openai_api_key",
          preferred: false,
          modelCatalog: {
            state: "credential_derived",
            choices: ["openai/gpt-6"],
            freshness: "fresh",
            models: [model("gpt-6")],
          },
        },
      ],
    };

    startConfiguredRun({
      roster: [codex],
      selectedTargets: [
        {
          harness: "codex",
          providerModelId: "gpt-6",
          credentialId,
          credentialSource: "byo_api_key",
        },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
      start,
    });

    expect(start).toHaveBeenCalledTimes(1);
    const request = start.mock.calls[0][0];
    expect(request).toEqual(
      expect.objectContaining({
        selection: "codex",
        model: "openai/gpt-6",
        credentialId,
      }),
    );
    expect(request).not.toHaveProperty("gateway");
  });

  it("carries the target's launch options into the launch request (layer 3)", () => {
    const credentialId = "55555555-5555-4555-8555-555555555555";
    const start = vi.fn().mockResolvedValue({});
    const codex: AgentRosterEntry = {
      name: "codex",
      state: "available",
      credentialProvider: "openai",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: credentialId,
      satisfyingCredentialSource: "byo_api_key",
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["openai"],
        credentialChannel: "model_connection",
        gatewaySmokeProven: false,
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "credential_derived", choices: ["openai/gpt-6"] },
      launchOptions: [
        {
          name: "reasoning_effort",
          kind: "enum",
          choices: ["low", "high", "xhigh"],
          source: "cli_flag",
          catalogField: "efforts",
        },
      ],
    };

    startConfiguredRun({
      roster: [codex],
      selectedTargets: [
        {
          harness: "codex",
          providerModelId: "openai/gpt-6",
          credentialId,
          credentialSource: "byo_api_key",
          options: { reasoning_effort: "xhigh" },
        },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
      start,
    });

    expect(start).toHaveBeenCalledWith(
      expect.objectContaining({
        selection: "codex",
        agentOptions: { reasoning_effort: "xhigh" },
      }),
    );
  });
});

describe("the run setup's boot disk", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("goes to the API with the lane it was typed for, and with no other lane", async () => {
    const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const sandboxes: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith(`/tasks/${taskId}`)) return Response.json({ task_id: taskId });
      if (!url.endsWith("/jobs")) return Response.json({}, { status: 404 });
      sandboxes.push(JSON.parse(String(init?.body)).sandbox);
      return Response.json({
        job_id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb", submitted_at: "2026-09-15T00:00:00Z",
        kind: "harbor_run", status: "pending", estimated_usd: 1, trial_ids: [],
      });
    }));
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([runCredential()]);
    stubAgentRoster({ items: [liveAgent("aider")], total: 1, limit: 100, offset: 0 });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useRunSetupController(taskId, "dev-contributor"), { wrapper });
    await waitFor(() => expect(result.current.picker.agents).toHaveLength(1));
    act(() => result.current.setTarget(target));
    await waitFor(() => expect(result.current.roster).toHaveLength(1));
    await waitFor(() => expect(result.current.targetRefusal).toBeNull());
    /** Press start and wait for the request the API got. */
    const press = async (sent: number) => {
      act(() => result.current.start());
      await waitFor(() => expect(sandboxes).toHaveLength(sent));
    };

    act(() => result.current.setSandboxProvider("gcpbatch"));
    act(() => result.current.setSandboxDiskGb(80));
    await press(1);
    // The API refuses a disk on a lane that sizes none, and that lane shows no field to clear it.
    act(() => result.current.setSandboxProvider("docker"));
    await press(2);
    act(() => result.current.setSandboxProvider("gcpbatch"));
    await press(3);

    expect(sandboxes).toEqual([
      { provider: "gcpbatch", disk_gb: 80 },
      { provider: "docker" },
      { provider: "gcpbatch", disk_gb: 80 },
    ]);
  });
});
