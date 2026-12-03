import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";
import * as datasetApi from "@/data/dataset-client";
import * as api from "@/data/client";
import { queryKeys } from "@/data/hooks";
import { stubAgentRoster } from "@/data/roster.test-support";
import { datasetSource, sourceKey } from "@/data/run-groups-client";
import * as runGroupsApi from "@/data/run-groups-client";
import * as personNamesApi from "@/data/person-names-client";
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

/** Render the launcher with a fresh query cache and choose the ready local lane. */
async function renderLauncher() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const view = render(
    <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor" />,
    { wrapper: Wrapper },
  );
  fireEvent.click(await view.findByRole("radio", { name: "Local Docker" }));
  return { ...view, client };
}

const judgeSources: readonly JudgeSourceCatalog[] = [];

beforeEach(() => {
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

afterEach(() => {
  vi.restoreAllMocks();
  window.localStorage.clear();
  window.sessionStorage.clear();
  vi.unstubAllGlobals();
});

describe("BenchmarkRunLauncher Studio reconciliation", () => {
  it.each([
    "renamed", "uncertified", "roster updates first", "run joins save", "target only", "detail rejected", "REST refetch pending", "Zero alias before detail", "REST alias before terminal",
    "Zero judge alias before detail", "REST judge alias before terminal",
    "detail before Zero target retry", "detail before Zero judge retry",
    "detail before REST target retry", "detail before REST judge retry",
  ] as const)("checks the Studio target and judge after Studio settings settle (%s)", async (scenario) => {
    const restHandoff = scenario === "detail before REST target retry" || scenario === "detail before REST judge retry";
    const detailHandoff = scenario === "detail before Zero target retry" || scenario === "detail before Zero judge retry" || restHandoff;
    const renamed = scenario !== "uncertified";
    const rosterFirst = scenario === "roster updates first";
    const judgeOnly = scenario === "Zero judge alias before detail" || scenario === "REST judge alias before terminal" || scenario === "detail before Zero judge retry" || scenario === "detail before REST judge retry";
    const zeroPublication = scenario === "Zero alias before detail" || scenario === "Zero judge alias before detail";
    const restPublication = scenario === "REST alias before terminal" || scenario === "REST judge alias before terminal";
    let progressChanged: (() => void) | undefined;
    if (restPublication) {
      const readUntil = liveEvents.readUntil;
      vi.spyOn(liveEvents, "readUntil").mockImplementation((live, options) => readUntil(live, {
        ...options,
        onReread: (read) => { options.onReread?.(read); progressChanged = read; },
      }));
    }
    const joinsSave = scenario === "run joins save" || zeroPublication;
    const targetOnly = scenario === "target only";
    const detailRejected = scenario === "detail rejected";
    const restRefetchPending = scenario === "REST refetch pending" || restHandoff;
    const endpointId = "1a2b3c4d-0000-4000-8000-000000000001";
    const previousAlias = "sh-1a2b3c4d-muse";
    const currentAlias = renamed ? "sh-1a2b3c4d-muse-q8" : previousAlias;
    const createdAt = "2026-09-02T10:00:00Z";
    const oldModel = {
      model_id: "muse", display_name: "MUSE", gateway_alias: previousAlias,
      harbor_model_name: `openai/${previousAlias}`, supports_tools: true, supports_vision: false,
      supports_reasoning: null, context_length: 4096, loaded: true, quantization: "Q4_K_M",
      judge_certified: true, judge_certified_at: null, judge_certification_reason: null,
      seen_at: createdAt, disappeared_at: null, parallel_slots: 1,
      load_options: {native_context_length: 128000, context_length: 4096, parallel_slots: 1,
        gguf_variant: "Q4_K_M", speculative_decoding: null, server_build: null},
    };
    const display = {
      label: "Studio", access: "relay", server_kind: "unsloth_studio", public_url: null,
      relay_port: null, has_upstream_key: false, anthropic_dialect: true, last_probe_at: null,
      models: [oldModel],
    };
    const zero = vi.spyOn(zeroReads, "useZeroVaultEndpoints").mockReturnValue(restRefetchPending || restPublication ? undefined : [{
      endpointId, userId: "dev-contributor", createdAt: Date.parse(createdAt), revokedAt: null,
      status: "connected", lastSeenAt: null, label: null, display,
    }]);
    const judgeCatalog = {
      id: "self-hosted", state: "live" as const, label: "Self-hosted", credentialProvider: "openai",
      credentialKinds: [], credentialRequired: false, judgeRoutePrefix: "openai",
    };
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{...judgeCatalog, models: [{slug: previousAlias, efforts: []}]}]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({items: [task(1)], total: 1, limit: 500, offset: 0});
    const agent = {...gatewayOnlyEntry(), selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: [previousAlias], models: [{
        providerModelId: previousAlias, harborModelName: `openai/${previousAlias}`, displayName: "MUSE",
        contextLength: 4096, inputModalities: ["text"], outputModalities: ["text"],
        supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
      }],
    }} satisfies AgentRosterEntry;
    if (detailHandoff) agent.selfHostedModels = {
      ...agent.selfHostedModels, choices: [previousAlias, currentAlias],
      models: [previousAlias, currentAlias].map((alias) => ({...agent.selfHostedModels.models[0],
        providerModelId: alias, harborModelName: `openai/${alias}`})),
    };
    const roster = stubAgentRoster({ items: [agent] });
    const judgeRefresh = Promise.withResolvers<void>();
    const detailRead = Promise.withResolvers<void>();
    const restRefresh = Promise.withResolvers<void>();
    const oldEndpoint = api.endpointFromWire(api.endpointWireSchema.parse({
      ...display, endpoint_id: endpointId, created_at: createdAt, last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const currentModel = {...oldModel, gateway_alias: currentAlias, harbor_model_name: `openai/${currentAlias}`,
      context_length: 128000, judge_certified: false,
      load_options: {...oldModel.load_options, context_length: 128000, gguf_variant: "Q8_0"}};
    const currentDisplay = {...display, models: [currentModel]};
    const currentEndpoint = api.endpointFromWire(api.endpointWireSchema.parse({
      ...currentDisplay, endpoint_id: endpointId, created_at: createdAt, last_seen_at: null, revoked_at: null, status: "connected",
    }));
    if (restRefetchPending) vi.mocked(api.fetchEndpoints).mockResolvedValue([oldEndpoint]);
    if (restPublication) vi.mocked(api.fetchEndpoints)
      .mockResolvedValueOnce([oldEndpoint]).mockResolvedValueOnce([oldEndpoint]).mockResolvedValueOnce([oldEndpoint])
      .mockResolvedValue([currentEndpoint]);
    const detail = vi.fn(/** Only the owner detail has the new alias while Zero still reports the old one. */ async () => {
      if (joinsSave) await detailRead.promise;
      if (detailRejected) return Response.json({detail: "Could not read the Studio endpoint."}, {status: 503});
      return Response.json({
        ...display, endpoint_id: endpointId, created_at: createdAt, last_seen_at: null, revoked_at: null,
        status: "connected", models: [{...oldModel, gateway_alias: currentAlias, harbor_model_name: `openai/${currentAlias}`,
          context_length: 128000, judge_certified: false,
          load_options: {...oldModel.load_options, context_length: 128000, gguf_variant: renamed ? "Q8_0" : "Q4_K_M"}}],
      });
    });
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith(`/settings/endpoints/${endpointId}`) && init?.method === "GET"
        ? detail()
        : previousFetch(input, init));
    const status = {state: "loaded" as const, phase: null, fraction: null, bytesLoaded: null,
      bytesTotal: null, startedAt: null, error: null};
    const load = vi.spyOn(api, "loadStudioModel").mockImplementation(/** The post-load catalog updates before the endpoint replica. */ async () => {
      if (rosterFirst) {
        roster.serve({items: [{...agent, selfHostedModels: {
          ...agent.selfHostedModels,
          choices: [currentAlias],
          models: agent.selfHostedModels.models.map((model) => ({
            ...model, providerModelId: currentAlias, harborModelName: `openai/${currentAlias}`,
          })),
        }}]});
      }
      vi.mocked(api.fetchJudgeCatalog).mockImplementation(/** Hold judge invalidation while the roster publishes the new alias. */ async () => {
        if (rosterFirst || restRefetchPending || (restPublication && vi.mocked(api.fetchJudgeCatalog).mock.calls.length >= 4)) await judgeRefresh.promise;
        const aliases = joinsSave ? [previousAlias, currentAlias] : [detailRejected ? previousAlias : currentAlias];
        return [{...judgeCatalog, models: aliases.map((slug) => ({slug, efforts: []}))}];
      });
      return restPublication ? {...status, state: "loading" as const} : status;
    });
    vi.spyOn(api, "studioLoadProgress").mockResolvedValue(status);
    vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{harness: "grok-build", providerModelId: judgeOnly ? "openai/gpt-5-mini" : previousAlias}],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: {overlayId: "", compare: false}, automaticRetries: 1, runLane: "docker",
      judge: {backend: targetOnly ? "" : "self-hosted", model: targetOnly ? "" : previousAlias, effort: "", credentialId: ""},
    });
    try {
      const { client, rerender } = await renderLauncher();
      const context = await screen.findByLabelText("Context length");
      if (!targetOnly) expect(screen.getByRole("combobox", {name: /^judge model/})).toHaveValue(previousAlias);
      expect(detail).not.toHaveBeenCalled();
      expect(api.fetchEndpoints).toHaveBeenCalledTimes(restRefetchPending || restPublication ? 1 : 0);
      fireEvent.change(context, {target: {value: "128000"}});
      if (renamed) fireEvent.change(screen.getByLabelText("GGUF variant"), {target: {value: "Q8_0"}});
      if (joinsSave) {
        await act(async () => { fireEvent.click(screen.getByRole("button", {name: "Save settings"})); });
        expect(detail).toHaveBeenCalledOnce();
        if (zeroPublication) {
          zero.mockReturnValue([{
            endpointId, userId: "dev-contributor", createdAt: Date.parse(createdAt), revokedAt: null,
            status: "connected", lastSeenAt: null, label: null, display: currentDisplay,
          }]);
          rerender(<BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor" />);
        }
      }
      const launch = screen.getByRole("button", {name: "Launch run group"});
      expect(launch).toBeEnabled();
      await act(async () => { fireEvent.click(launch); });
      if (restPublication) {
        expect(progressChanged).toBeDefined();
        await act(async () => { progressChanged!(); });
        await waitFor(() => expect(client.getQueryData<readonly typeof oldEndpoint[]>(queryKeys.endpoints("dev-contributor"))
          ?.[0]?.models[0]?.gatewayAlias).toBe(currentAlias));
        await act(async () => { judgeRefresh.resolve(); });
      }
      if (joinsSave) {
        expect(submit).not.toHaveBeenCalled();
        await act(async () => { detailRead.resolve(); });
      }
      expect(load).toHaveBeenCalledOnce();
      if (rosterFirst) {
        await waitFor(/** The agent roster finishes its refresh before the load action. */ () =>
          expect(client.getQueryData<AgentRosterEntry>(queryKeys.agentModels("dev-contributor", "grok-build"))
            ?.selfHostedModels?.choices).toEqual([currentAlias]));
        await act(async () => { judgeRefresh.resolve(); });
      }
      if (restRefetchPending) {
        const key = queryKeys.endpoints("dev-contributor");
        const state = () => client.getQueryState(key);
        await waitFor(/** The load's REST refresh has completed while judge invalidation still waits. */ () => {
          expect(api.fetchEndpoints).toHaveBeenCalledTimes(3);
          expect(state()).toMatchObject({status: "success", fetchStatus: "idle", isInvalidated: false});
        });
        vi.mocked(api.fetchEndpoints).mockImplementation(/** Independently start a pending background list refresh. */ async () => {
          await restRefresh.promise;
          return [oldEndpoint];
        });
        await act(async () => { void client.refetchQueries({queryKey: key, exact: true}); });
        expect(state()).toMatchObject({status: "success", fetchStatus: "fetching", isInvalidated: false});
        await act(async () => { judgeRefresh.resolve(); });
      }
      expect(submit).not.toHaveBeenCalled();
      const expectedAlias = detailRejected ? previousAlias : currentAlias;
      expect(readLaunchDraft(slot)?.targets[0]?.providerModelId).toBe(judgeOnly ? "openai/gpt-5-mini" : expectedAlias);
      if (!targetOnly) expect(screen.getByRole("combobox", {name: /^judge model/})).toHaveValue(expectedAlias);
      if (detailRejected) {
        expect(screen.getByText(/Model settings were not applied/)).toBeVisible();
        expect(screen.getAllByText("Could not read the Studio endpoint.")[0]).toBeVisible();
      } else {
        expect(screen.getByText(renamed ? /Model variant updated/ : /Servers.*Certify judge/)).toBeVisible();
      }
      if (detailHandoff) {
        if (restHandoff) {
          await act(async () => { restRefresh.resolve(); });
          await waitFor(() => expect(client.getQueryState(queryKeys.endpoints("dev-contributor")))
            .toMatchObject({status: "success", fetchStatus: "idle", isInvalidated: false}));
        }
        expect(screen.getByLabelText("Context length")).toHaveValue(128000);
        const retry = screen.getByRole("button", {name: "Retry launch"});
        expect(retry).toBeEnabled();
        await act(async () => { fireEvent.click(retry); });
        expect(screen.getByText(/Servers.*Certify judge/)).toBeVisible();
        expect(submit).not.toHaveBeenCalled();
      }
      expect(detail).toHaveBeenCalledTimes(restPublication ? 0 : detailHandoff && !restHandoff ? 2 : 1);
      expect(api.fetchEndpoints).toHaveBeenCalledTimes(restHandoff ? 6 : restRefetchPending || restPublication ? 4 : 0);
    } finally {
      judgeRefresh.resolve();
      detailRead.resolve();
      restRefresh.resolve();
      window.sessionStorage.clear();
      vi.unstubAllGlobals();
    }
  });

  it("refuses launch when the owner endpoint detail is revoked", async () => {
    const endpointId = "1a2b3c4d-0000-4000-8000-000000000001";
    const alias = "sh-1a2b3c4d-muse";
    const createdAt = "2026-09-02T10:00:00Z";
    const oldModel = {
      model_id: "muse", display_name: "MUSE", gateway_alias: alias,
      harbor_model_name: `openai/${alias}`, supports_tools: true, supports_vision: false,
      supports_reasoning: null, context_length: 4096, loaded: true, quantization: "Q4_K_M",
      judge_certified: true, judge_certified_at: null, judge_certification_reason: null,
      seen_at: createdAt, disappeared_at: null, parallel_slots: 1,
      load_options: {native_context_length: 128000, context_length: 4096, parallel_slots: 1,
        gguf_variant: "Q4_K_M", speculative_decoding: null, server_build: null},
    };
    const display = {
      label: "Studio", access: "relay", server_kind: "unsloth_studio", public_url: null,
      relay_port: null, has_upstream_key: false, anthropic_dialect: true, last_probe_at: null,
      models: [oldModel],
    };
    vi.spyOn(zeroReads, "useZeroVaultEndpoints").mockReturnValue([{
      endpointId, userId: "dev-contributor", createdAt: Date.parse(createdAt), revokedAt: null,
      status: "connected", lastSeenAt: null, label: null, display,
    }]);
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{
      id: "self-hosted", state: "live", label: "Self-hosted", credentialProvider: "openai",
      credentialKinds: [], credentialRequired: false, judgeRoutePrefix: "openai", models: [{slug: alias, efforts: []}],
    }]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({items: [task(1)], total: 1, limit: 500, offset: 0});
    const agent = {...gatewayOnlyEntry(), selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: [alias], models: [{
        providerModelId: alias, harborModelName: `openai/${alias}`, displayName: "MUSE",
        contextLength: 4096, inputModalities: ["text"], outputModalities: ["text"],
        supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
      }],
    }} satisfies AgentRosterEntry;
    stubAgentRoster({items: [agent]});
    const detail = vi.fn(async () => Response.json({
      ...display, endpoint_id: endpointId, created_at: createdAt, last_seen_at: null,
      revoked_at: "2026-09-02T11:00:00Z", status: "revoked",
    }));
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith(`/settings/endpoints/${endpointId}`) && init?.method === "GET"
        ? detail()
        : previousFetch(input, init));
    const status = {state: "loaded" as const, phase: null, fraction: null,
      bytesLoaded: null, bytesTotal: null, startedAt: null, error: null};
    vi.spyOn(api, "loadStudioModel").mockResolvedValue(status);
    vi.spyOn(api, "studioLoadProgress").mockResolvedValue(status);
    vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{harness: "grok-build", providerModelId: alias}],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: {overlayId: "", compare: false}, automaticRetries: 1, runLane: "docker",
      judge: {backend: "self-hosted", model: alias, effort: "", credentialId: ""},
    });

    await renderLauncher();
    fireEvent.change(await screen.findByLabelText("Context length"), {target: {value: "128000"}});
    fireEvent.change(screen.getByLabelText("GGUF variant"), {target: {value: "Q8_0"}});
    fireEvent.click(screen.getByRole("button", {name: "Launch run group"}));

    expect(await screen.findAllByText("The Studio endpoint was revoked.")).not.toHaveLength(0);
    expect(detail).toHaveBeenCalledOnce();
    expect(submit).not.toHaveBeenCalled();
  });

  it("keeps a newer judge choice made while manual settings await owner detail", async () => {
    const endpointId = "1a2b3c4d-0000-4000-8000-000000000001";
    const previousAlias = "sh-1a2b3c4d-muse";
    const currentAlias = "sh-1a2b3c4d-muse-q8";
    const chosenAlias = "sh-1a2b3c4d-other";
    const createdAt = "2026-09-02T10:00:00Z";
    const oldModel = {
      model_id: "muse", display_name: "MUSE", gateway_alias: previousAlias,
      harbor_model_name: `openai/${previousAlias}`, supports_tools: true, supports_vision: false,
      supports_reasoning: null, context_length: 4096, loaded: true, quantization: "Q4_K_M",
      judge_certified: true, judge_certified_at: null, judge_certification_reason: null,
      seen_at: createdAt, disappeared_at: null, parallel_slots: 1,
      load_options: {native_context_length: 128000, context_length: 4096, parallel_slots: 1,
        gguf_variant: "Q4_K_M", speculative_decoding: null, server_build: null},
    };
    const display = {
      label: "Studio", access: "relay", server_kind: "unsloth_studio", public_url: null,
      relay_port: null, has_upstream_key: false, anthropic_dialect: true, last_probe_at: null,
      models: [oldModel],
    };
    vi.spyOn(zeroReads, "useZeroVaultEndpoints").mockReturnValue([{
      endpointId, userId: "dev-contributor", createdAt: Date.parse(createdAt), revokedAt: null,
      status: "connected", lastSeenAt: null, label: null, display,
    }]);
    const judgeCatalog = {
      id: "self-hosted", state: "live" as const, label: "Self-hosted", credentialProvider: "openai",
      credentialKinds: [], credentialRequired: false, judgeRoutePrefix: "openai",
    };
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{...judgeCatalog, models: [
      previousAlias, currentAlias, chosenAlias,
    ].map((slug) => ({slug, efforts: []}))}]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({items: [task(1)], total: 1, limit: 500, offset: 0});
    const agent = {...gatewayOnlyEntry(), selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: [previousAlias], models: [{
        providerModelId: previousAlias, harborModelName: `openai/${previousAlias}`, displayName: "MUSE",
        contextLength: 4096, inputModalities: ["text"], outputModalities: ["text"],
        supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
      }],
    }} satisfies AgentRosterEntry;
    stubAgentRoster({items: [agent]});
    const detailRead = Promise.withResolvers<void>();
    const detail = vi.fn(async () => {
      await detailRead.promise;
      return Response.json({
        ...display, endpoint_id: endpointId, created_at: createdAt, last_seen_at: null,
        revoked_at: null, status: "connected", models: [{...oldModel,
          gateway_alias: currentAlias, harbor_model_name: `openai/${currentAlias}`,
          context_length: 128000, judge_certified: false,
          load_options: {...oldModel.load_options, context_length: 128000, gguf_variant: "Q8_0"}}],
      });
    });
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith(`/settings/endpoints/${endpointId}`) && init?.method === "GET"
        ? detail()
        : previousFetch(input, init));
    const status = {state: "loaded" as const, phase: null, fraction: null,
      bytesLoaded: null, bytesTotal: null, startedAt: null, error: null};
    vi.spyOn(api, "loadStudioModel").mockResolvedValue(status);
    vi.spyOn(api, "studioLoadProgress").mockResolvedValue(status);
    vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{harness: "grok-build", providerModelId: previousAlias}],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: {overlayId: "", compare: false}, automaticRetries: 1, runLane: "docker",
      judge: {backend: "self-hosted", model: previousAlias, effort: "", credentialId: ""},
    });

    try {
      await renderLauncher();
      fireEvent.change(await screen.findByLabelText("Context length"), {target: {value: "128000"}});
      fireEvent.change(screen.getByLabelText("GGUF variant"), {target: {value: "Q8_0"}});
      await act(async () => { fireEvent.click(screen.getByRole("button", {name: "Save settings"})); });
      expect(detail).toHaveBeenCalledOnce();
      const judge = screen.getByRole("combobox", {name: /^judge model/});
      fireEvent.change(judge, {target: {value: chosenAlias}});
      expect(judge).toHaveValue(chosenAlias);

      await act(async () => { detailRead.resolve(); });

      expect(judge).toHaveValue(chosenAlias);
      expect(readLaunchDraft(slot)?.judge.model).toBe(chosenAlias);
    } finally {
      detailRead.resolve();
    }
  });

});
