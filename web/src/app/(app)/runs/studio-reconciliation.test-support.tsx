import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { vi } from "vitest";

import type { AgentRosterEntry } from "@/contracts";
import * as api from "@/data/client";
import * as datasetApi from "@/data/dataset-client";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as runGroupsApi from "@/data/run-groups-client";
import { datasetSource, sourceKey } from "@/data/run-groups-client";
import { launchDraftSlot, writeLaunchDraft } from "@/lib/launch-draft";
import * as liveEvents from "@/lib/live-events";
import * as zeroReads from "@/lib/zero-reads";

import { BenchmarkRunLauncher } from "./benchmark-run-launcher";
import {
  LAUNCHER_TEST_DATASET_ID as DATASET_ID,
  runGroup,
  task,
} from "./benchmark-run-launcher.test-support";

export { DATASET_ID };

const CREDENTIAL_ID = "d13b3791-bba3-4ba8-a328-ad21f0696510";
export const JUDGE_CREDENTIAL_ID = "8b5d42ab-2692-4787-8f92-1bc591dff778";
export const ENDPOINT_ID = "1a2b3c4d-0000-4000-8000-000000000001";
export const PREVIOUS_ALIAS = "sh-1a2b3c4d-muse";
export const CURRENT_ALIAS = "sh-1a2b3c4d-muse-q8";
export const CREATED_AT = "2026-09-02T10:00:00Z";

/** A native agent row whose credential-derived model comes from OpenRouter. */
function rosterEntry(): AgentRosterEntry {
  return {
    name: "aider",
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: CREDENTIAL_ID,
    satisfyingCredentialSource: "byo_api_key",
    routing: {
      classification: "shared-routing",
      routingMechanism: "resolved_model_connection",
      acceptedProviders: ["openrouter"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: "fixture-proof",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: ["vendor/model"],
      freshness: "fresh",
      models: [],
      providerTotal: 1,
      truncated: false,
    },
  };
}

/** An agent row with the gateway route used by the Studio reconciliation cases. */
export function gatewayOnlyEntry(): AgentRosterEntry {
  return {
    ...rosterEntry(),
    name: "grok-build",
    credentialProvider: undefined,
    credentialKinds: [],
    satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined,
    routing: {
      ...rosterEntry().routing,
      classification: "adapter-routing",
      routingMechanism: "agent_env",
      gatewaySmokeProven: true,
      gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
    },
    modelCatalog: { state: "gateway_proven", choices: ["openai/gpt-5-mini"] },
    gatewayModels: { state: "gateway_proven", choices: ["openai/gpt-5-mini"] },
  };
}

/** Readiness fixtures mirror the API's docker and GCP Batch lanes. */
export function laneReadiness() {
  return {
    lanes: [
      { provider: "docker" as const, label: "Local Docker", description: "this worker", acceptsDrafts: true, ready: true, reason: null },
      { provider: "gcpbatch" as const, label: "GCP Batch", description: "GCP Batch", acceptsDrafts: true, ready: true, reason: null },
    ],
  };
}

/** Build wire-format model, display, and parsed `ModelEndpoint` fixtures for Studio reconciliation tests. */
function buildEndpointFixtures(renamed: boolean) {
  const currentAlias = renamed ? CURRENT_ALIAS : PREVIOUS_ALIAS;
  const oldModel = {
    model_id: "muse", display_name: "MUSE", gateway_alias: PREVIOUS_ALIAS,
    harbor_model_name: `openai/${PREVIOUS_ALIAS}`, supports_tools: true, supports_vision: false,
    supports_reasoning: null, context_length: 4096, loaded: true, quantization: "Q4_K_M",
    judge_certified: true, judge_certified_at: null, judge_certification_reason: null,
    seen_at: CREATED_AT, disappeared_at: null, parallel_slots: 1,
    load_options: {
      native_context_length: 128000, context_length: 4096, parallel_slots: 1,
      gguf_variant: "Q4_K_M", speculative_decoding: null, server_build: null,
    },
  };
  const oldDisplay = {
    label: "Studio", access: "relay", server_kind: "unsloth_studio", public_url: null,
    relay_port: null, has_upstream_key: false, anthropic_dialect: true, last_probe_at: null,
    models: [oldModel],
  };
  const currentModel = {
    ...oldModel,
    gateway_alias: currentAlias,
    harbor_model_name: `openai/${currentAlias}`,
    context_length: 128000,
    judge_certified: false,
    load_options: { ...oldModel.load_options, context_length: 128000, gguf_variant: renamed ? "Q8_0" : "Q4_K_M" },
  };
  const currentDisplay = { ...oldDisplay, models: [currentModel] };
  const oldEndpoint = api.endpointFromWire(api.endpointWireSchema.parse({
    ...oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT, last_seen_at: null, revoked_at: null, status: "connected",
  }));
  const currentEndpoint = api.endpointFromWire(api.endpointWireSchema.parse({
    ...currentDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT, last_seen_at: null, revoked_at: null, status: "connected",
  }));
  return { currentAlias, oldModel, oldDisplay, currentModel, currentDisplay, oldEndpoint, currentEndpoint };
}

export interface StudioHarnessOptions {
  readonly renamed?: boolean;
  readonly transport?: "zero" | "rest";
  readonly pick?: "both" | "target" | "judge";
  readonly includeBothRosterAliases?: boolean;
  readonly initialJudgeAliases?: readonly string[];
  readonly detailMode?: "immediate" | "held" | "rejected" | "revoked";
  readonly loadState?: "loaded" | "loading";
  readonly holdJudgeAfterLoad?: boolean;
  readonly holdJudgeAtCall?: number;
  readonly rosterUpdatesOnLoad?: boolean;
  readonly restPublishesOnFourthRead?: boolean;
  readonly taskCount?: number;
}

/** Convert a judge alias slug into a catalog model option with no effort levels. */
function toJudgeChoice(slug: string) {
  return { slug, efforts: [] as string[] };
}

/** Build one self-hosted MUSE roster row for *alias*. */
function toRosterModel(alias: string) {
  return {
    providerModelId: alias,
    harborModelName: `openai/${alias}`,
    displayName: "MUSE",
    contextLength: 4096,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [] as string[],
    price: null,
    efforts: [] as string[],
    isFree: true,
    available: true,
  };
}

/** Build a 1-based corpus task fixture for *index*. */
function numberedTask(_unused: unknown, index: number) {
  return task(index + 1);
}

/** Wire mocks, draft state, and deferred controls for one Studio launcher reconciliation test. */
export function setupStudioHarness(options: StudioHarnessOptions = {}) {
  const {
    renamed = true,
    transport = "zero",
    pick = "both",
    includeBothRosterAliases = false,
    initialJudgeAliases = [PREVIOUS_ALIAS],
    detailMode = "immediate",
    loadState = "loaded",
    holdJudgeAfterLoad = false,
    holdJudgeAtCall,
    rosterUpdatesOnLoad = false,
    restPublishesOnFourthRead = false,
    taskCount = 1,
  } = options;
  const fixtures = buildEndpointFixtures(renamed);
  const { currentAlias, oldDisplay, currentDisplay, oldEndpoint, currentEndpoint } = fixtures;

  const zero = vi.spyOn(zeroReads, "useZeroVaultEndpoints").mockReturnValue(
    transport === "zero"
      ? [{
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: oldDisplay,
      }]
      : undefined,
  );
  if (transport === "rest") {
    if (restPublishesOnFourthRead) {
      vi.mocked(api.fetchEndpoints)
        .mockResolvedValueOnce([oldEndpoint])
        .mockResolvedValueOnce([oldEndpoint])
        .mockResolvedValueOnce([oldEndpoint])
        .mockResolvedValue([currentEndpoint]);
    } else {
      vi.mocked(api.fetchEndpoints).mockResolvedValue([oldEndpoint]);
    }
  }

  let progressChanged: (() => void) | undefined;
  if (loadState === "loading") {
    const readUntil = liveEvents.readUntil;
    vi.spyOn(liveEvents, "readUntil").mockImplementation(/** Capture live progress reread trigger. */ (live, readOptions) => readUntil(live, {
      ...readOptions,
      onReread: /** Record the reread callback for deterministic test stepping. */ (read) => {
        readOptions.onReread?.(read);
        progressChanged = read;
      },
    }));
  }

  const judgeCatalog = {
    id: "self-hosted", state: "live" as const, label: "Self-hosted", credentialProvider: "openai",
    credentialKinds: [], credentialRequired: false, judgeRoutePrefix: "openai",
  };
  vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([
    { ...judgeCatalog, models: initialJudgeAliases.map(toJudgeChoice) },
  ]);
  const corpusTasks = Array.from({ length: taskCount }, numberedTask);
  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: corpusTasks, total: taskCount, limit: 500, offset: 0 });

  const initialChoices = includeBothRosterAliases ? [PREVIOUS_ALIAS, currentAlias] : [PREVIOUS_ALIAS];
  const agent = {
    ...gatewayOnlyEntry(),
    selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: initialChoices,
      models: initialChoices.map(toRosterModel),
    },
  } satisfies AgentRosterEntry;
  const roster = stubAgentRoster({ items: [agent] });

  const detailRead = Promise.withResolvers<void>();
  const judgeRefresh = Promise.withResolvers<void>();
  const detail = vi.fn(/** Serve owner endpoint detail under the configured mode. */ async () => {
    if (detailMode === "held") await detailRead.promise;
    if (detailMode === "rejected") return Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 });
    if (detailMode === "revoked") {
      return Response.json({
        ...oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT, last_seen_at: null,
        revoked_at: "2026-09-02T11:00:00Z", status: "revoked",
      });
    }
    return Response.json({
      ...currentDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT, last_seen_at: null,
      revoked_at: null, status: "connected",
    });
  });
  const previousFetch = globalThis.fetch;
  vi.stubGlobal("fetch", /** Intercept owner endpoint detail GETs while forwarding all other fetches. */ (input: RequestInfo | URL, init?: RequestInit) =>
    String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET"
      ? detail()
      : previousFetch(input, init));

  const terminalStatus = {
    state: "loaded" as const, phase: null, fraction: null, bytesLoaded: null,
    bytesTotal: null, startedAt: null, error: null,
  };
  const load = vi.spyOn(api, "loadStudioModel").mockImplementation(/** Simulate post-load catalog and judge invalidation timing. */ async () => {
    if (rosterUpdatesOnLoad) {
      roster.serve({
        items: [{
          ...agent,
          selfHostedModels: {
            ...agent.selfHostedModels,
            choices: [currentAlias],
            models: [toRosterModel(currentAlias)],
          },
        }],
      });
    }
    vi.mocked(api.fetchJudgeCatalog).mockImplementation(/** Serve post-load judge catalog with optional hold. */ async () => {
      const shouldHold = holdJudgeAfterLoad
        || (holdJudgeAtCall !== undefined && vi.mocked(api.fetchJudgeCatalog).mock.calls.length >= holdJudgeAtCall);
      if (shouldHold) await judgeRefresh.promise;
      let aliases: readonly string[];
      if (initialJudgeAliases.length > 1) aliases = initialJudgeAliases;
      else if (detailMode === "held") aliases = [PREVIOUS_ALIAS, currentAlias];
      else if (detailMode === "rejected") aliases = [PREVIOUS_ALIAS];
      else aliases = [currentAlias];
      return [{ ...judgeCatalog, models: aliases.map(toJudgeChoice) }];
    });
    return loadState === "loading" ? { ...terminalStatus, state: "loading" as const } : terminalStatus;
  });
  vi.spyOn(api, "studioLoadProgress").mockResolvedValue(terminalStatus);
  vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
  const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());

  const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
  writeLaunchDraft(slot, {
    targets: [{ harness: "grok-build", providerModelId: pick === "judge" ? "openai/gpt-5-mini" : PREVIOUS_ALIAS }],
    rounds: 1, maxConcurrency: null, useActiveSkill: false,
    skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
    judge: { backend: pick === "target" ? "" : "self-hosted", model: pick === "target" ? "" : PREVIOUS_ALIAS, effort: "", credentialId: "" },
  });

  /** Render the launcher with a fresh query client and select Local Docker. */
  async function renderLauncher(props: Partial<Parameters<typeof BenchmarkRunLauncher>[0]> = {}) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    /** Provide an isolated React Query client to the rendered launcher. */
    function Wrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }
    const view = render(
      <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor" {...props} />,
      { wrapper: Wrapper },
    );
    fireEvent.click(await view.findByRole("radio", { name: "Local Docker" }));
    return { ...view, client };
  }

  /** Edit context length (and variant when renamed) in the mounted Studio editor. */
  async function editStudioSettings() {
    fireEvent.change(await screen.findByLabelText("Context length"), { target: { value: "128000" } });
    if (renamed) fireEvent.change(screen.getByLabelText("GGUF variant"), { target: { value: "Q8_0" } });
  }

  /** Publish the updated endpoint display through the mocked Zero feed and rerender. */
  function publishZeroUpdate(rerender: (ui: ReactNode) => void) {
    zero.mockReturnValue([{
      endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
      status: "connected", lastSeenAt: null, label: null, display: currentDisplay,
    }]);
    rerender(<BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor" />);
  }

  return {
    ...fixtures,
    corpusTasks,
    slot,
    detail,
    detailRead,
    judgeRefresh,
    load,
    submit,
    zero,
    getProgressChanged: /** Return the captured live-progress callback. */ () => progressChanged,
    renderLauncher,
    editStudioSettings,
    publishZeroUpdate,
    cleanup: /** Resolve any pending deferred promises so tests never leak handles. */ () => {
      detailRead.resolve();
      judgeRefresh.resolve();
    },
  };
}
