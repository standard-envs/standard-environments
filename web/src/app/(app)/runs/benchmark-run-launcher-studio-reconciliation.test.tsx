import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, ModelEndpoint } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";
import * as api from "@/data/client";
import * as datasetApi from "@/data/dataset-client";
import { queryKeys } from "@/data/hooks";
import * as personNamesApi from "@/data/person-names-client";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as runGroupsApi from "@/data/run-groups-client";
import { datasetSource, sourceKey } from "@/data/run-groups-client";
import * as skillOverlaysApi from "@/data/skill-overlays-client";
import { launchDraftSlot, readLaunchDraft, writeLaunchDraft } from "@/lib/launch-draft";
import * as liveEvents from "@/lib/live-events";
import * as zeroReads from "@/lib/zero-reads";

import { BenchmarkRunLauncher } from "./benchmark-run-launcher";
import {
  judgeCredential,
  LAUNCHER_TEST_DATASET_ID as DATASET_ID,
  runGroup,
  task,
} from "./benchmark-run-launcher.test-support";

const CREDENTIAL_ID = "d13b3791-bba3-4ba8-a328-ad21f0696510";
const JUDGE_CREDENTIAL_ID = "8b5d42ab-2692-4787-8f92-1bc591dff778";
const ENDPOINT_ID = "1a2b3c4d-0000-4000-8000-000000000001";
const PREVIOUS_ALIAS = "sh-1a2b3c4d-muse";
const CURRENT_ALIAS = "sh-1a2b3c4d-muse-q8";
const CREATED_AT = "2026-09-02T10:00:00Z";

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
function gatewayOnlyEntry(): AgentRosterEntry {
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
function laneReadiness() {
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

interface StudioHarnessOptions {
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

/** Wire mocks, draft state, and deferred controls for one Studio launcher reconciliation test. */
function setupStudioHarness(options: StudioHarnessOptions = {}) {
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
    { ...judgeCatalog, models: initialJudgeAliases.map(/** Build judge model choice. */ (slug) => ({ slug, efforts: [] })) },
  ]);
  const corpusTasks = Array.from({ length: taskCount }, /** Build numbered corpus task. */ (_, index) => task(index + 1));
  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: corpusTasks, total: taskCount, limit: 500, offset: 0 });

  const initialChoices = includeBothRosterAliases ? [PREVIOUS_ALIAS, currentAlias] : [PREVIOUS_ALIAS];
  const agent = {
    ...gatewayOnlyEntry(),
    selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: initialChoices,
      models: initialChoices.map(/** Build self-hosted roster row. */ (alias) => ({
        providerModelId: alias, harborModelName: `openai/${alias}`, displayName: "MUSE",
        contextLength: 4096, inputModalities: ["text"], outputModalities: ["text"],
        supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
      })),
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
            models: agent.selfHostedModels.models.map(/** Update roster alias to the new variant. */ (model) => ({
              ...model, providerModelId: currentAlias, harborModelName: `openai/${currentAlias}`,
            })),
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
      return [{ ...judgeCatalog, models: aliases.map(/** Build refreshed judge choice. */ (slug) => ({ slug, efforts: [] })) }];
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
    /** Provide isolated React Query client. */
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

const judgeSources: readonly JudgeSourceCatalog[] = [];

beforeEach(/** Seed shared launcher API stubs before each test. */ () => {
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue(laneReadiness());
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue(judgeSources);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([
    judgeCredential("f170263d-a7da-4471-9eb4-97d1972ba455", "first judge"),
    judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
  ]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  vi.spyOn(skillOverlaysApi, "fetchSkillOverlays").mockResolvedValue([]);
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
});

afterEach(/** Restore spies and clear browser storage after each test. */ () => {
  vi.restoreAllMocks();
  window.localStorage.clear();
  window.sessionStorage.clear();
  vi.unstubAllGlobals();
});

describe("BenchmarkRunLauncher Studio reconciliation", /** Focused reconciliation suites replacing the monolithic matrix. */ () => {
  describe("owner-detail alias, certification, and failure handling", /** Verify variant rekeying, judge certification, target-only, 503, and revocation paths. */ () => {
    it("rekeys both target and judge and asks to retry when a Studio variant changes alias", /** Renamed variant requires retry without submitting the old alias. */ async () => {
      const h = setupStudioHarness({ renamed: true });
      try {
        await h.renderLauncher();
        await h.editStudioSettings();
        expect(h.detail).not.toHaveBeenCalled();
        await act(/** Click Launch to trigger settings save + detail reconciliation. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        expect(h.load).toHaveBeenCalledOnce();
        expect(h.detail).toHaveBeenCalledOnce();
        expect(h.submit).not.toHaveBeenCalled();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(CURRENT_ALIAS);
        expect(screen.getByRole("combobox", { name: /^judge model/ })).toHaveValue(CURRENT_ALIAS);
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
      } finally {
        h.cleanup();
      }
    });

    it("blocks launch with a certification error when a same-alias save clears judge certification", /** Same-alias save reads fresh uncertified detail and blocks launch. */ async () => {
      const h = setupStudioHarness({ renamed: false });
      try {
        await h.renderLauncher();
        await h.editStudioSettings();
        await act(/** Launch saves context change without renaming alias. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        expect(h.detail).toHaveBeenCalledOnce();
        expect(h.submit).not.toHaveBeenCalled();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(PREVIOUS_ALIAS);
        expect(screen.getByText(/Servers.*Certify judge/)).toBeVisible();
      } finally {
        h.cleanup();
      }
    });

    it("holds submission when only the selected Studio target is rekeyed without a judge", /** Target-only alias change must still set rekeyed and require retry. */ async () => {
      const h = setupStudioHarness({ pick: "target" });
      try {
        await h.renderLauncher();
        await h.editStudioSettings();
        await act(/** Launch saves target variant rename with no Studio judge. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        expect(h.detail).toHaveBeenCalledOnce();
        expect(h.submit).not.toHaveBeenCalled();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(CURRENT_ALIAS);
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
      } finally {
        h.cleanup();
      }
    });

    it("surfaces a detail read failure without submitting or mutating the draft alias", /** HTTP 503 from owner detail must block launch and keep the draft intact. */ async () => {
      const h = setupStudioHarness({ detailMode: "rejected" });
      try {
        await h.renderLauncher();
        await h.editStudioSettings();
        await act(/** Launch hits 503 on owner detail read. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        expect(h.detail).toHaveBeenCalledOnce();
        expect(h.submit).not.toHaveBeenCalled();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(PREVIOUS_ALIAS);
        expect(screen.getByText(/Model settings were not applied/)).toBeVisible();
        expect(screen.getAllByText("Could not read the Studio endpoint.")[0]).toBeVisible();
      } finally {
        h.cleanup();
      }
    });

    it("refuses launch when the owner endpoint detail is revoked", /** Revoked detail row blocks submission immediately. */ async () => {
      const h = setupStudioHarness({ detailMode: "revoked" });
      try {
        await h.renderLauncher();
        await h.editStudioSettings();
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        expect(await screen.findAllByText("The Studio endpoint was revoked.")).not.toHaveLength(0);
        expect(h.detail).toHaveBeenCalledOnce();
        expect(h.submit).not.toHaveBeenCalled();
      } finally {
        h.cleanup();
      }
    });
  });

  describe("concurrent save, catalog, and selection races", /** Verify joined saves, roster/REST timing races, judge re-pick, and controlled-selection changes. */ () => {
    it("holds a launch that joins an in-flight manual settings save awaiting owner detail", /** Joining an active manual save still receives rekeyed status and blocks submit. */ async () => {
      const h = setupStudioHarness({ detailMode: "held" });
      try {
        await h.renderLauncher();
        await h.editStudioSettings();
        await act(/** Start manual save whose owner-detail GET stays pending. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
        });
        expect(h.detail).toHaveBeenCalledOnce();
        await act(/** Click Launch while manual save awaits detail. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        expect(h.submit).not.toHaveBeenCalled();
        await act(/** Release held owner detail. */ async () => {
          h.detailRead.resolve();
        });
        expect(h.submit).not.toHaveBeenCalled();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(CURRENT_ALIAS);
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
      } finally {
        h.cleanup();
      }
    });

    it("reconciles cleanly when the agent roster updates before judge invalidation completes", /** Roster publishing the new alias first must not drop reconciliation. */ async () => {
      const h = setupStudioHarness({ rosterUpdatesOnLoad: true, holdJudgeAfterLoad: true });
      try {
        const { client } = await h.renderLauncher();
        await h.editStudioSettings();
        await act(/** Start Launch while judge catalog refresh stays held. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        await waitFor(/** Wait for agent roster to publish the renamed alias. */ () =>
          expect(client.getQueryData<AgentRosterEntry>(queryKeys.agentModels("dev-contributor", "grok-build"))
            ?.selfHostedModels?.choices).toEqual([CURRENT_ALIAS]));
        await act(/** Release held judge catalog refresh. */ async () => {
          h.judgeRefresh.resolve();
        });
        expect(h.detail).toHaveBeenCalledOnce();
        expect(h.submit).not.toHaveBeenCalled();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(CURRENT_ALIAS);
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
      } finally {
        h.cleanup();
      }
    });

    it("reads owner detail when a background REST endpoint refetch is still in flight", /** Pending REST list refetch must not be treated as a fresh authoritative list. */ async () => {
      const h = setupStudioHarness({ transport: "rest", holdJudgeAfterLoad: true });
      const restRefresh = Promise.withResolvers<void>();
      try {
        const { client } = await h.renderLauncher();
        expect(api.fetchEndpoints).toHaveBeenCalledTimes(1);
        await h.editStudioSettings();
        await act(/** Start Launch while judge refresh stays held. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        const key = queryKeys.endpoints("dev-contributor");
        await waitFor(/** Wait for load's REST endpoint refresh to finish while judge still waits. */ () => {
          expect(api.fetchEndpoints).toHaveBeenCalledTimes(3);
          expect(client.getQueryState(key)).toMatchObject({ status: "success", fetchStatus: "idle", isInvalidated: false });
        });
        vi.mocked(api.fetchEndpoints).mockImplementation(/** Hold an independent background endpoint refetch. */ async () => {
          await restRefresh.promise;
          return [h.oldEndpoint];
        });
        await act(/** Start background refetch so query fetchStatus becomes fetching. */ async () => {
          void client.refetchQueries({ queryKey: key, exact: true });
        });
        await act(/** Release judge catalog refresh so reconciliation runs while REST is fetching. */ async () => {
          h.judgeRefresh.resolve();
        });
        expect(h.detail).toHaveBeenCalledOnce();
        expect(api.fetchEndpoints).toHaveBeenCalledTimes(4);
        expect(h.submit).not.toHaveBeenCalled();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(CURRENT_ALIAS);
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
      } finally {
        restRefresh.resolve();
        h.cleanup();
      }
    });

    it("keeps a newer judge choice made while manual settings await owner detail", /** User changing judge model mid-save must not be overwritten by the old save's detail. */ async () => {
      const chosenAlias = "sh-1a2b3c4d-other";
      const h = setupStudioHarness({
        detailMode: "held",
        initialJudgeAliases: [PREVIOUS_ALIAS, CURRENT_ALIAS, chosenAlias],
      });
      try {
        await h.renderLauncher();
        await h.editStudioSettings();
        await act(/** Trigger manual save whose owner-detail read is held. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
        });
        expect(h.detail).toHaveBeenCalledOnce();
        const judge = screen.getByRole("combobox", { name: /^judge model/ });
        fireEvent.change(judge, { target: { value: chosenAlias } });
        expect(judge).toHaveValue(chosenAlias);
        await act(/** Release held owner detail. */ async () => {
          h.detailRead.resolve();
        });
        expect(judge).toHaveValue(chosenAlias);
        expect(readLaunchDraft(h.slot)?.judge.model).toBe(chosenAlias);
      } finally {
        h.cleanup();
      }
    });

    it("discards a held owner-detail reply or failure after the controlled selection changes", /** Item 3: changing controlled taskSelection while detail is pending discards both stale rekeying and stale errors. */ async () => {
      const h = setupStudioHarness({
        includeBothRosterAliases: true,
        initialJudgeAliases: [PREVIOUS_ALIAS, CURRENT_ALIAS],
        taskCount: 2,
      });
      const firstDetail = Promise.withResolvers<Response>();
      const secondDetail = Promise.withResolvers<Response>();
      let detailCalls = 0;
      const previousFetch = globalThis.fetch;
      vi.stubGlobal("fetch", /** Serve two explicitly controlled owner-detail responses. */ (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
          detailCalls += 1;
          return detailCalls === 1 ? firstDetail.promise : secondDetail.promise;
        }
        return previousFetch(input, init);
      });
      const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
      const selectionB = { mode: "subset" as const, taskIds: [h.corpusTasks[1]!.id] };
      const selectionC = { mode: "all" as const };
      try {
        const view = await h.renderLauncher({
          taskSelection: selectionA,
          totalTaskCount: 2,
          selectedTaskCount: 1,
        });
        await h.editStudioSettings();
        await act(/** Start manual save on selection A with owner detail held. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
        });
        expect(detailCalls).toBe(1);

        view.rerender(
          <BenchmarkRunLauncher
            source={datasetSource(DATASET_ID)}
            devUserId="dev-contributor"
            taskSelection={selectionB}
            totalTaskCount={2}
            selectedTaskCount={1}
          />,
        );
        await act(/** Resolve selection A's held detail with a renamed alias after selection B is active. */ async () => {
          firstDetail.resolve(Response.json({
            ...h.currentDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
            last_seen_at: null, revoked_at: null, status: "connected",
          }));
        });
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(PREVIOUS_ALIAS);
        expect(screen.getByRole("combobox", { name: /^judge model/ })).toHaveValue(PREVIOUS_ALIAS);
        expect(screen.queryByText(/Model variant updated/)).not.toBeInTheDocument();

        await act(/** Start a second manual save on selection B with owner detail held. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
        });
        expect(detailCalls).toBe(2);
        view.rerender(
          <BenchmarkRunLauncher
            source={datasetSource(DATASET_ID)}
            devUserId="dev-contributor"
            taskSelection={selectionC}
            totalTaskCount={2}
            selectedTaskCount={2}
          />,
        );
        await act(/** Reject selection B's held detail after selection C is active. */ async () => {
          secondDetail.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        });
        expect(screen.queryByText("Could not read the Studio endpoint.")).not.toBeInTheDocument();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(PREVIOUS_ALIAS);
      } finally {
        firstDetail.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
        secondDetail.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
        h.cleanup();
      }
    });

    it("repeats Studio verification instead of submitting stale picks when a launch on selection B joins selection A's failing save", /** A joined launch after a controlled selection change re-verifies endpoint detail instead of accepting a discarded error. */ async () => {
      const h = setupStudioHarness({ detailMode: "held", taskCount: 2 });
      const firstDetail = Promise.withResolvers<Response>();
      let detailCalls = 0;
      const previousFetch = globalThis.fetch;
      vi.stubGlobal("fetch", /** Hold selection A's failing detail GET and return renamed detail on selection B's re-verification. */ (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
          detailCalls += 1;
          if (detailCalls === 1) return firstDetail.promise;
          return Promise.resolve(Response.json({
            ...h.currentDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
            last_seen_at: null, revoked_at: null, status: "connected",
          }));
        }
        return previousFetch(input, init);
      });
      const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
      const selectionB = { mode: "subset" as const, taskIds: [h.corpusTasks[1]!.id] };
      try {
        const view = await h.renderLauncher({
          taskSelection: selectionA,
          totalTaskCount: 2,
          selectedTaskCount: 1,
        });
        await h.editStudioSettings();
        await act(/** Start manual save on selection A with owner detail held. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
        });
        expect(detailCalls).toBe(1);

        view.rerender(
          <BenchmarkRunLauncher
            source={datasetSource(DATASET_ID)}
            devUserId="dev-contributor"
            taskSelection={selectionB}
            totalTaskCount={2}
            selectedTaskCount={1}
          />,
        );
        await act(/** Click Launch on selection B to join selection A's in-flight save. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        await act(/** Fail selection A's held detail with 503 after selection B joined the save. */ async () => {
          firstDetail.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        });
        expect(detailCalls).toBe(2);
        expect(h.submit).not.toHaveBeenCalled();
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
        expect(screen.queryByText("Could not read the Studio endpoint.")).not.toBeInTheDocument();
        expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(h.currentAlias);
      } finally {
        firstDetail.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
        h.cleanup();
      }
    });

    it("compares repeated verification against the current launch's model alias when the feed already advanced A -> B -> C", /** Re-verifying after a stale callback must diff against the newer launch's live B alias so a B -> C rename blocks submission. */ async () => {
      const aliasC = "sh-1a2b3c4d-muse-q6k";
      const h = setupStudioHarness({
        detailMode: "held",
        pick: "judge",
        taskCount: 2,
        includeBothRosterAliases: true,
        initialJudgeAliases: [PREVIOUS_ALIAS, "sh-1a2b3c4d-muse-q8"],
      });
      const displayB = {
        ...h.currentDisplay,
        models: [{ ...h.currentDisplay.models[0]!, judge_certified: true }],
      };
      const displayC = {
        ...h.currentDisplay,
        models: [{
          ...h.currentDisplay.models[0]!,
          gateway_alias: aliasC,
          harbor_model_name: `openai/${aliasC}`,
          context_length: 64000,
          judge_certified: false,
          load_options: { ...h.currentDisplay.models[0]!.load_options, context_length: 64000, gguf_variant: "Q6_K" },
        }],
      };
      const firstDetail = Promise.withResolvers<Response>();
      const secondSampling = Promise.withResolvers<void>();
      let detailCalls = 0;
      const previousFetch = globalThis.fetch;
      vi.stubGlobal("fetch", /** Hold selection A's failing detail GET and return C on selection B's repeated verification. */ (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
          detailCalls += 1;
          if (detailCalls === 1) return firstDetail.promise;
          return Promise.resolve(Response.json({
            ...displayC, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
            last_seen_at: null, revoked_at: null, status: "connected",
          }));
        }
        return previousFetch(input, init);
      });
      const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
      const selectionB = { mode: "subset" as const, taskIds: [h.corpusTasks[1]!.id] };
      try {
        const view = await h.renderLauncher({
          taskSelection: selectionA,
          totalTaskCount: 2,
          selectedTaskCount: 1,
        });
        await h.editStudioSettings();
        await act(/** Start manual save on selection A (capturing alias A) with owner detail held. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
        });
        expect(detailCalls).toBe(1);

        // Feed advances to B while selection switches to B and the user picks B for judge.
        h.zero.mockReturnValue([{
          endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
          status: "connected", lastSeenAt: null, label: null, display: displayB,
        }]);
        view.rerender(
          <BenchmarkRunLauncher
            source={datasetSource(DATASET_ID)}
            devUserId="dev-contributor"
            taskSelection={selectionB}
            totalTaskCount={2}
            selectedTaskCount={1}
          />,
        );
        await act(/** Pick the newly published alias B for judge before launching selection B. */ async () => {
          fireEvent.change(screen.getByRole("combobox", { name: /^judge model/ }), {
            target: { value: h.currentAlias },
          });
        });
        expect(screen.getByRole("combobox", { name: /^judge model/ })).toHaveValue(h.currentAlias);
        vi.mocked(api.setEndpointModelSampling).mockImplementationOnce(/** Hold B's sampling save until A's stale detail settles. */ () => secondSampling.promise);
        await act(/** Launch selection B while selection A's stale detail read is still pending. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        expect(detailCalls).toBe(1);
        await act(/** Settle selection A's stale detail while launch B owns studioSave, then finish B's sampling save. */ async () => {
          firstDetail.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
          await Promise.resolve();
          secondSampling.resolve();
        });
        expect(detailCalls).toBe(2);
        expect(h.submit).not.toHaveBeenCalled();
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
        expect(readLaunchDraft(h.slot)?.judge.model).toBe(aliasC);
      } finally {
        firstDetail.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
        secondSampling.resolve();
        h.cleanup();
      }
    });
  });

  describe("feed publication arriving before detail or terminal load", /** Verify Zero and REST list updates arriving early still rekey both target and judge cleanly. */ () => {
    it.each(["both", "judge"] as const)(
      "rekeys cleanly when Zero publishes the new alias before held owner detail finishes (%s pick)",
      /** Zero feed advancing while manual save awaits detail still blocks launch for retry. */
      async (pick) => {
        const h = setupStudioHarness({ detailMode: "held", pick });
        try {
          const { rerender } = await h.renderLauncher();
          await h.editStudioSettings();
          await act(/** Trigger manual save with detail held. */ async () => {
            fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
          });
          expect(h.detail).toHaveBeenCalledOnce();
          h.publishZeroUpdate(rerender);
          await act(/** Launch joins the manual save after Zero already advanced. */ async () => {
            fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
          });
          expect(h.submit).not.toHaveBeenCalled();
          await act(/** Release held owner detail. */ async () => {
            h.detailRead.resolve();
          });
          expect(h.detail).toHaveBeenCalledOnce();
          expect(h.submit).not.toHaveBeenCalled();
          expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(pick === "judge" ? "openai/gpt-5-mini" : CURRENT_ALIAS);
          expect(screen.getByRole("combobox", { name: /^judge model/ })).toHaveValue(CURRENT_ALIAS);
          expect(screen.getByText(/Model variant updated/)).toBeVisible();
        } finally {
          h.cleanup();
        }
      },
    );

    it.each(["both", "judge"] as const)(
      "reuses the fresh REST endpoint list without an extra detail GET when REST publishes before terminal progress (%s pick)",
      /** REST list advancing during load progress avoids a redundant owner-detail GET. */
      async (pick) => {
        const h = setupStudioHarness({
          transport: "rest",
          pick,
          loadState: "loading",
          restPublishesOnFourthRead: true,
          holdJudgeAtCall: 4,
        });
        try {
          const { client } = await h.renderLauncher();
          await h.editStudioSettings();
          await act(/** Launch starts load returning loading state. */ async () => {
            fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
          });
          const progressChanged = h.getProgressChanged();
          expect(progressChanged).toBeDefined();
          await act(/** Trigger progress poll that resolves loaded and refreshes REST list. */ async () => {
            progressChanged!();
          });
          await waitFor(/** Wait for REST endpoints cache to carry the new alias. */ () =>
            expect(client.getQueryData<readonly ModelEndpoint[]>(queryKeys.endpoints("dev-contributor"))
              ?.[0]?.models[0]?.gatewayAlias).toBe(CURRENT_ALIAS));
          await act(/** Release judge catalog refresh. */ async () => {
            h.judgeRefresh.resolve();
          });
          expect(h.detail).not.toHaveBeenCalled();
          expect(api.fetchEndpoints).toHaveBeenCalledTimes(4);
          expect(h.submit).not.toHaveBeenCalled();
          expect(readLaunchDraft(h.slot)?.targets[0]?.providerModelId).toBe(pick === "judge" ? "openai/gpt-5-mini" : CURRENT_ALIAS);
          expect(screen.getByRole("combobox", { name: /^judge model/ })).toHaveValue(CURRENT_ALIAS);
          expect(screen.getByText(/Model variant updated/)).toBeVisible();
        } finally {
          h.cleanup();
        }
      },
    );
  });

  describe("detail handoff carried into retry before feed catches up", /** Verify bridged context and uncertified judge facts hold across Retry launch on both Zero and REST. */ () => {
    it.each(["both", "judge"] as const)(
      "preserves confirmed Studio facts on Retry launch while Zero still reports the old alias (%s pick)",
      /** Detail handoff keeps 128000 context and uncertified judge guard across Retry launch. */
      async (pick) => {
        const h = setupStudioHarness({ transport: "zero", pick, includeBothRosterAliases: true });
        try {
          await h.renderLauncher();
          await h.editStudioSettings();
          await act(/** First Launch saves variant rename and blocks for retry. */ async () => {
            fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
          });
          expect(screen.getByText(/Model variant updated/)).toBeVisible();
          expect(screen.getByLabelText("Context length")).toHaveValue(128000);
          const retry = screen.getByRole("button", { name: "Retry launch" });
          expect(retry).toBeEnabled();
          await act(/** Retry launch checks uncertified bridged model and blocks without submitting. */ async () => {
            fireEvent.click(retry);
          });
          expect(screen.getByText(/Servers.*Certify judge/)).toBeVisible();
          expect(h.detail).toHaveBeenCalledTimes(2);
          expect(h.submit).not.toHaveBeenCalled();
        } finally {
          h.cleanup();
        }
      },
    );

    it.each(["both", "judge"] as const)(
      "preserves confirmed Studio facts on Retry launch while REST still reports the old alias (%s pick)",
      /** Detail handoff keeps 128000 context and uncertified judge guard across Retry launch over REST. */
      async (pick) => {
        const h = setupStudioHarness({
          transport: "rest",
          pick,
          includeBothRosterAliases: true,
          holdJudgeAfterLoad: true,
        });
        const restRefresh = Promise.withResolvers<void>();
        try {
          const { client } = await h.renderLauncher();
          await h.editStudioSettings();
          await act(/** First Launch triggers load and waits on judge refresh. */ async () => {
            fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
          });
          const key = queryKeys.endpoints("dev-contributor");
          await waitFor(/** Wait for load's REST endpoint refresh to complete. */ () => {
            expect(api.fetchEndpoints).toHaveBeenCalledTimes(3);
            expect(client.getQueryState(key)).toMatchObject({ status: "success", fetchStatus: "idle", isInvalidated: false });
          });
          vi.mocked(api.fetchEndpoints).mockImplementation(/** Hold background REST refetch returning the old alias. */ async () => {
            await restRefresh.promise;
            return [h.oldEndpoint];
          });
          await act(/** Start background refetch and release judge refresh. */ async () => {
            void client.refetchQueries({ queryKey: key, exact: true });
            h.judgeRefresh.resolve();
          });
          expect(screen.getByText(/Model variant updated/)).toBeVisible();
          await act(/** Settle background REST refetch still carrying the old alias. */ async () => {
            restRefresh.resolve();
          });
          await waitFor(/** Confirm REST query settled idle with the old alias while handoff keeps 128000. */ () =>
            expect(client.getQueryState(key)).toMatchObject({ status: "success", fetchStatus: "idle", isInvalidated: false }));
          expect(screen.getByLabelText("Context length")).toHaveValue(128000);
          const retry = screen.getByRole("button", { name: "Retry launch" });
          expect(retry).toBeEnabled();
          await act(/** Retry launch sees bridged uncertified judge without submitting. */ async () => {
            fireEvent.click(retry);
          });
          expect(screen.getByText(/Servers.*Certify judge/)).toBeVisible();
          expect(h.detail).toHaveBeenCalledOnce();
          expect(api.fetchEndpoints).toHaveBeenCalledTimes(6);
          expect(h.submit).not.toHaveBeenCalled();
        } finally {
          restRefresh.resolve();
          h.cleanup();
        }
      },
    );
  });
});
