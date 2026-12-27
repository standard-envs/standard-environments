import { act, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as api from "@/data/client";
import * as personNamesApi from "@/data/person-names-client";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as runGroupsApi from "@/data/run-groups-client";
import { datasetSource } from "@/data/run-groups-client";
import * as skillOverlaysApi from "@/data/skill-overlays-client";
import { readLaunchDraft, writeLaunchDraft } from "@/lib/launch-draft";

import { BenchmarkRunLauncher } from "./benchmark-run-launcher";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import {
  applyStudioEndpointDetail,
  createStudioSave,
  freshStudioEndpoints,
  recordUnverifiedStudioModel,
  refreshStudioEndpointSettings,
  verifyLaunchStudioRefreshes,
  type PendingStudioRefresh,
  type SupersededStudioRefresh,
} from "./studio-launch-verification";
import { judgeCredential } from "./benchmark-run-launcher.test-support";
import {
  CREATED_AT,
  CURRENT_ALIAS,
  DATASET_ID,
  ENDPOINT_ID,
  gatewayOnlyEntry,
  JUDGE_CREDENTIAL_ID,
  laneReadiness,
  PREVIOUS_ALIAS,
  setupStudioHarness,
} from "./studio-reconciliation.test-support";

const ENDPOINT_B_ID = "2b3c4d5e-0000-4000-8000-000000000002";

beforeEach(/** Seed shared launcher API stubs before each test. */ () => {
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue(laneReadiness());
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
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
  vi.unstubAllGlobals();
});

// Review finding shown invalid: these cases stay in this file. A 1,000-line split is a cap,
// and no measured incident is recorded for it.
describe("BenchmarkRunLauncher Studio refresh scoping and error propagation", /** Verify pending and superseded Studio refreshes only govern models used by the active launch. */ () => {
  it("does not wait on or recheck a removed Studio model when launching a hosted model", /** Unrelated pending Studio reads from an earlier selection never delay or block a hosted launch. */ async () => {
    const h = setupStudioHarness({ detailMode: "held", pick: "judge", taskCount: 2 });
    const held1 = Promise.withResolvers<Response>();
    let detailCalls = 0;
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Hold selection A's detail GET and return revoked on any subsequent read. */ (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        detailCalls += 1;
        if (detailCalls === 1) return held1.promise;
        return Promise.resolve(Response.json({
          ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: "2026-09-02T11:00:00Z", status: "revoked",
        }));
      }
      return previousFetch(input, init);
    });
    const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
    const selectionB = { mode: "subset" as const, taskIds: [h.corpusTasks[1]!.id] };
    try {
      const view = await h.renderLauncher({ taskSelection: selectionA, totalTaskCount: 2, selectedTaskCount: 1 });
      await h.editStudioSettings();
      await act(/** Start manual Studio save on selection A with owner detail held. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      expect(detailCalls).toBe(1);
      view.rerender(
        <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor"
          taskSelection={selectionB} totalTaskCount={2} selectedTaskCount={1} />,
      );
      await act(/** Switch judge off Studio so selection B launches only hosted models. */ async () => {
        fireEvent.change(screen.getByRole("combobox", { name: "judge" }), { target: { value: "" } });
      });
      await act(/** Click Launch on selection B while the removed Studio model's detail read is still pending. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      expect(h.submit).toHaveBeenCalledOnce();
      expect(detailCalls).toBe(1);
    } finally {
      held1.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      h.cleanup();
    }
  });

  it("ignores a disappeared unrelated superseded model while launching a different Studio model", /** Stale superseded refreshes from a removed model never block another Studio model's launch. */ async () => {
    const nemotronA = "sh-2b3c4d5e-nemotron";
    const h = setupStudioHarness({ detailMode: "held", pick: "judge", taskCount: 2, initialJudgeAliases: [PREVIOUS_ALIAS, nemotronA] });
    const nemotronModel = {
      ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
      gateway_alias: nemotronA, harbor_model_name: `openai/${nemotronA}`,
    };
    const epBDisplay = { ...h.oldDisplay, label: "Studio B", models: [nemotronModel] };
    h.zero.mockReturnValue([
      {
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: h.oldDisplay,
      },
      {
        endpointId: ENDPOINT_B_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: epBDisplay,
      },
    ]);
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{
      id: "self-hosted", state: "live" as const, label: "Self-hosted", credentialProvider: "openai",
      credentialKinds: [], credentialRequired: false, judgeRoutePrefix: "openai",
      models: [
        { slug: PREVIOUS_ALIAS, efforts: [] },
        { slug: nemotronA, efforts: [] },
      ],
    }]);
    const heldMuse = Promise.withResolvers<Response>();
    const holdNemotronSampling = Promise.withResolvers<void>();
    let epADetailCalls = 0;
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Hold muse's detail read on ep A, return empty models on any retry, and return nemotron on ep B. */ (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        epADetailCalls += 1;
        if (epADetailCalls === 1) return heldMuse.promise;
        return Promise.resolve(Response.json({
          ...h.oldDisplay, models: [], endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      if (url.endsWith(`/settings/endpoints/${ENDPOINT_B_ID}`) && init?.method === "GET") {
        return Promise.resolve(Response.json({
          ...epBDisplay, endpoint_id: ENDPOINT_B_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      return previousFetch(input, init);
    });
    const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
    const selectionB = { mode: "subset" as const, taskIds: [h.corpusTasks[1]!.id] };
    try {
      const view = await h.renderLauncher({ taskSelection: selectionA, totalTaskCount: 2, selectedTaskCount: 1 });
      await h.editStudioSettings();
      await act(/** Start manual save on muse under selection A with detail held. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      expect(epADetailCalls).toBe(1);
      view.rerender(
        <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor"
          taskSelection={selectionB} totalTaskCount={2} selectedTaskCount={1} />,
      );
      await act(/** Switch judge from muse to nemotron on selection B. */ async () => {
        fireEvent.change(screen.getByRole("combobox", { name: /^judge model/i }), { target: { value: nemotronA } });
      });
      fireEvent.change(screen.getByLabelText("Context length"), { target: { value: "64000" } });
      vi.mocked(api.loadStudioModel).mockImplementationOnce(/** Hold nemotron's load save so muse's stale read settles during launch B. */ async () => {
        await holdNemotronSampling.promise;
        return {
          state: "loaded" as const, phase: null, fraction: null, bytesLoaded: null,
          bytesTotal: null, startedAt: null, error: null,
        };
      });
      await act(/** Launch selection B using nemotron while muse's selection-A detail is still pending. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      await act(/** Settle muse's stale read into save.superseded, then finish nemotron's sampling save. */ async () => {
        heldMuse.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        await Promise.resolve();
        holdNemotronSampling.resolve();
      });
      expect(epADetailCalls).toBe(1);
      expect(h.submit).toHaveBeenCalledOnce();
    } finally {
      heldMuse.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      holdNemotronSampling.resolve();
      h.cleanup();
    }
  });

  it("refuses launch and retries with fresh verification when a same-selection pending refresh rejects after the editor unmounts", /** Rejected refreshes stay unverified across Retry launch until a fresh owner-detail read succeeds. */ async () => {
    const h = setupStudioHarness({ detailMode: "held", pick: "target", taskCount: 1 });
    const held1 = Promise.withResolvers<Response>();
    let detailCalls = 0;
    const emptyDisplay = { ...h.oldDisplay, models: [] };
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Hold initial detail GET, then return empty models on retry verification. */ (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        detailCalls += 1;
        if (detailCalls === 1) return held1.promise;
        return Promise.resolve(Response.json({
          ...emptyDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      return previousFetch(input, init);
    });
    const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
    try {
      const view = await h.renderLauncher({ taskSelection: selectionA, totalTaskCount: 1, selectedTaskCount: 1 });
      await h.editStudioSettings();
      await act(/** Start manual Studio save on selection A with detail held. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      // Feed drops the model on the same controlled selection so its editor unmounts.
      h.zero.mockReturnValue([{
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: emptyDisplay,
      }]);
      view.rerender(
        <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor"
          taskSelection={selectionA} totalTaskCount={1} selectedTaskCount={1} />,
      );
      await act(/** Click Launch on the same selection while the unmounted editor's detail read is pending. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      expect(h.submit).not.toHaveBeenCalled();
      await act(/** Fail the pending owner-detail read with 503. */ async () => {
        held1.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
      });
      expect(h.submit).not.toHaveBeenCalled();
      expect(screen.getByText(/Could not read the Studio endpoint/)).toBeVisible();
      await act(/** Clicking Retry launch must perform a fresh owner-detail check instead of submitting unverified. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Retry launch" }));
      });
      expect(detailCalls).toBe(2);
      expect(h.submit).not.toHaveBeenCalled();
      expect(screen.getByText(/Studio model is no longer available/)).toBeVisible();
    } finally {
      held1.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      h.cleanup();
    }
  });

  it("re-fetches independent superseded endpoints concurrently before reconciling", /** Independent superseded endpoints start their replay detail reads in parallel. */ async () => {
    const nemotronA = "sh-2b3c4d5e-nemotron";
    const nemotronB = "sh-2b3c4d5e-nemotron-q8";
    const h = setupStudioHarness({ detailMode: "held", pick: "target", taskCount: 2 });
    const nemotronOld = {
      ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
      gateway_alias: nemotronA, harbor_model_name: `openai/${nemotronA}`,
    };
    const nemotronNext = {
      ...nemotronOld, gateway_alias: nemotronB, harbor_model_name: `openai/${nemotronB}`,
      context_length: 64000, load_options: { ...nemotronOld.load_options, context_length: 64000, gguf_variant: "Q8_0" },
    };
    const epBDisplayOld = { ...h.oldDisplay, label: "Studio B", models: [nemotronOld] };
    const epBDisplayNext = { ...epBDisplayOld, models: [nemotronNext] };
    h.zero.mockReturnValue([
      {
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: h.oldDisplay,
      },
      {
        endpointId: ENDPOINT_B_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: epBDisplayOld,
      },
    ]);
    const choices = [PREVIOUS_ALIAS, CURRENT_ALIAS, nemotronA, nemotronB];
    stubAgentRoster({
      items: [{
        ...gatewayOnlyEntry(),
        harnessVersions: { versions: ["1.0.0", "0.9.0"], newestVersion: "1.0.0", syncedAt: "2026-10-07T10:00:00Z" },
        selfHostedModels: {
          state: "gateway_proven", freshness: "fresh", choices,
          models: choices.map(/** Build self-hosted roster row for each alias. */ (alias) => ({
            providerModelId: alias, harborModelName: `openai/${alias}`, displayName: alias.includes("nemotron") ? "Nemotron" : "MUSE",
            contextLength: 4096, inputModalities: ["text"], outputModalities: ["text"],
            supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
          })),
        },
      }],
    });
    const submitCompare = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue({
      comparisonId: "cmp-1", groups: [],
    } as never);
    writeLaunchDraft(h.slot, {
      targets: [
        { harness: "grok-build", harnessVersion: "1.0.0", providerModelId: PREVIOUS_ALIAS },
        { harness: "grok-build", harnessVersion: "0.9.0", providerModelId: nemotronA },
      ],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
    const heldA1 = Promise.withResolvers<Response>();
    const heldB1 = Promise.withResolvers<Response>();
    const replayA = Promise.withResolvers<Response>();
    const replayB = Promise.withResolvers<Response>();
    let epACalls = 0;
    let epBCalls = 0;
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Hold both initial detail reads and both replay reads to verify parallel replay fetches. */ (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        epACalls += 1;
        return epACalls === 1 ? heldA1.promise : replayA.promise;
      }
      if (url.endsWith(`/settings/endpoints/${ENDPOINT_B_ID}`) && init?.method === "GET") {
        epBCalls += 1;
        return epBCalls === 1 ? heldB1.promise : replayB.promise;
      }
      return previousFetch(input, init);
    });
    const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
    const selectionB = { mode: "subset" as const, taskIds: [h.corpusTasks[1]!.id] };
    try {
      const view = await h.renderLauncher({ taskSelection: selectionA, totalTaskCount: 2, selectedTaskCount: 1 });
      const ctxInputs = await screen.findAllByLabelText("Context length");
      const variantInputs = screen.getAllByLabelText("GGUF variant");
      fireEvent.change(ctxInputs[0]!, { target: { value: "128000" } });
      fireEvent.change(variantInputs[0]!, { target: { value: "Q8_0" } });
      fireEvent.change(ctxInputs[1]!, { target: { value: "128000" } });
      fireEvent.change(variantInputs[1]!, { target: { value: "Q8_0" } });
      const saveButtons = screen.getAllByRole("button", { name: "Save settings" });
      await act(/** Start manual saves on both endpoints under selection A. */ async () => {
        fireEvent.click(saveButtons[0]!);
        fireEvent.click(saveButtons[1]!);
      });
      expect([epACalls, epBCalls]).toEqual([1, 1]);
      view.rerender(
        <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor"
          taskSelection={selectionB} totalTaskCount={2} selectedTaskCount={1} />,
      );
      await act(/** Launch selection B so both pending saves join it. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      await act(/** Fail selection-A detail for ep A first so launch joins ep B's in-flight save next. */ async () => {
        heldA1.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
      });
      await act(/** Fail selection-A detail for ep B so selection B replays both endpoints. */ async () => {
        heldB1.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
      });
      // Both replay fetches must be in flight concurrently before either resolves.
      expect([epACalls, epBCalls]).toEqual([2, 2]);
      await act(/** Resolve both concurrent replay fetches. */ async () => {
        replayA.resolve(Response.json({
          ...h.currentDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
        replayB.resolve(Response.json({
          ...epBDisplayNext, endpoint_id: ENDPOINT_B_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      });
      expect(submitCompare).not.toHaveBeenCalled();
      expect(screen.getByText(/Model variant updated/)).toBeVisible();
      expect(readLaunchDraft(h.slot)?.targets.map(/** Extract updated target aliases. */ (t) => t.providerModelId)).toEqual([CURRENT_ALIAS, nemotronB]);
    } finally {
      heldA1.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      heldB1.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      replayA.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      replayB.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      h.cleanup();
    }
  });

  it("keeps a model unverified when a standalone refresh sees it missing from owner detail", /** A non-launch refresh whose owner detail omits the model must still require verification before launch. */ async () => {
    const h = setupStudioHarness({ detailMode: "held", pick: "target", taskCount: 1 });
    const emptyDisplay = { ...h.oldDisplay, models: [] };
    let detailCalls = 0;
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Return empty models on both the standalone manual save read and the later launch verification read. */ (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        detailCalls += 1;
        return Promise.resolve(Response.json({
          ...emptyDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      return previousFetch(input, init);
    });
    const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
    try {
      const view = await h.renderLauncher({ taskSelection: selectionA, totalTaskCount: 1, selectedTaskCount: 1 });
      await h.editStudioSettings();
      await act(/** Finish manual save with no active launch while owner detail omits the model. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      expect(detailCalls).toBe(1);
      // Feed drops the model so its settings editor unmounts before launch.
      h.zero.mockReturnValue([{
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: emptyDisplay,
      }]);
      view.rerender(
        <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor"
          taskSelection={selectionA} totalTaskCount={1} selectedTaskCount={1} />,
      );
      await act(/** Launch must still re-verify the missing model and refuse submission. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      expect(detailCalls).toBe(2);
      expect(h.submit).not.toHaveBeenCalled();
      expect(screen.getByText(/Studio model is no longer available/)).toBeVisible();
    } finally {
      h.cleanup();
    }
  });

  it("awaits pending endpoint verification when the user selects a renamed Studio alias before the endpoint snapshot updates", /** Selecting a renamed Studio alias from the judge catalog while Zero still shows the old alias must still await that endpoint's pending refresh. */ async () => {
    const h = setupStudioHarness({
      detailMode: "held",
      pick: "judge",
      initialJudgeAliases: [PREVIOUS_ALIAS, CURRENT_ALIAS],
      taskCount: 1,
    });
    const held1 = Promise.withResolvers<Response>();
    let detailCalls = 0;
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Hold the initial manual save detail read until launch is waiting on the renamed judge alias. */ (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        detailCalls += 1;
        return held1.promise;
      }
      return previousFetch(input, init);
    });
    try {
      await h.renderLauncher();
      await h.editStudioSettings();
      await act(/** Start manual save on the old alias with detail held. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      expect(detailCalls).toBe(1);
      await act(/** Pick the renamed alias from the judge catalog before the Zero endpoint snapshot catches up. */ async () => {
        fireEvent.change(screen.getByRole("combobox", { name: /^judge model/i }), { target: { value: CURRENT_ALIAS } });
      });
      await act(/** Launch must wait for the endpoint's pending refresh instead of submitting immediately. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      expect(h.submit).not.toHaveBeenCalled();
      await act(/** Resolve owner detail showing the renamed judge is uncertified. */ async () => {
        held1.resolve(Response.json({
          ...h.currentDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      });
      expect(h.submit).not.toHaveBeenCalled();
      expect(screen.getByText(/Servers.*Certify judge/)).toBeVisible();
    } finally {
      held1.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      h.cleanup();
    }
  });

  it("does not let a removed sibling model on the same endpoint block launching an unresolved renamed alias", /** Resolving an unresolved renamed alias against fresh detail must ignore a removed sibling model's unverified marker on the same endpoint. */ async () => {
    const nemotronA = "sh-1a2b3c4d-nemotron";
    const nemotronB = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({
      detailMode: "held",
      pick: "judge",
      initialJudgeAliases: [PREVIOUS_ALIAS, nemotronA, nemotronB],
      taskCount: 1,
    });
    const nemotronOld = {
      ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
      gateway_alias: nemotronA, harbor_model_name: `openai/${nemotronA}`, judge_certified: true,
    };
    const nemotronRenamed = {
      ...nemotronOld, gateway_alias: nemotronB, harbor_model_name: `openai/${nemotronB}`,
      judge_certified: true, load_options: { ...nemotronOld.load_options, gguf_variant: "Q8_0" },
    };
    const twoModelDisplay = { ...h.oldDisplay, models: [h.oldModel, nemotronOld] };
    const renamedWithoutMuse = { ...h.oldDisplay, models: [nemotronRenamed] };
    h.zero.mockReturnValue([{
      endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
      status: "connected", lastSeenAt: null, label: null, display: twoModelDisplay,
    }]);
    let detailCalls = 0;
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Fail muse's standalone detail read, then return fresh detail with only nemotronB present. */ (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        detailCalls += 1;
        if (detailCalls === 1) {
          return Promise.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        }
        return Promise.resolve(Response.json({
          ...renamedWithoutMuse, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      return previousFetch(input, init);
    });
    try {
      await h.renderLauncher();
      await h.editStudioSettings();
      await act(/** Run a failing standalone manual save on muse so ep-1:muse stays in unverifiedStudioModels. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      expect(detailCalls).toBe(1);
      await act(/** Pick nemotron's renamed alias before Zero catches up from nemotronA to nemotronB. */ async () => {
        fireEvent.change(screen.getByRole("combobox", { name: /^judge model/i }), { target: { value: nemotronB } });
      });
      await act(/** Launch must verify nemotronB from fresh detail without throwing over removed muse. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      expect(detailCalls).toBe(2);
      expect(h.submit).toHaveBeenCalledOnce();
    } finally {
      h.cleanup();
    }
  });

  it("checks all prefix-colliding endpoints before refusing an unresolved renamed Studio alias", /** An unverified marker on a different endpoint sharing the same 8-hex prefix must not refuse a model owned by a colliding sibling endpoint. */ async () => {
    const collidingEndpointId = "1a2b3c4d-0000-4000-8000-000000000002";
    const nemotronA = "sh-1a2b3c4d-nemotron";
    const nemotronB = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({
      detailMode: "held",
      pick: "judge",
      initialJudgeAliases: [PREVIOUS_ALIAS, nemotronA, nemotronB],
      taskCount: 1,
    });
    const nemotronOld = {
      ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
      gateway_alias: nemotronA, harbor_model_name: `openai/${nemotronA}`, judge_certified: true,
    };
    const nemotronRenamed = {
      ...nemotronOld, gateway_alias: nemotronB, harbor_model_name: `openai/${nemotronB}`,
      judge_certified: true, load_options: { ...nemotronOld.load_options, gguf_variant: "Q8_0" },
    };
    const ep2Old = { ...h.oldDisplay, label: "Studio Colliding", models: [nemotronOld] };
    const ep2Renamed = { ...ep2Old, models: [nemotronRenamed] };
    h.zero.mockReturnValue([
      {
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: h.oldDisplay,
      },
      {
        endpointId: collidingEndpointId, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: ep2Old,
      },
    ]);
    let ep1Calls = 0;
    let ep2Calls = 0;
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Fail ep1's standalone save, then return ep1 without nemotronB and ep2 with nemotronB. */ (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        ep1Calls += 1;
        if (ep1Calls === 1) {
          return Promise.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        }
        return Promise.resolve(Response.json({
          ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      if (url.endsWith(`/settings/endpoints/${collidingEndpointId}`) && init?.method === "GET") {
        ep2Calls += 1;
        return Promise.resolve(Response.json({
          ...ep2Renamed, endpoint_id: collidingEndpointId, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      return previousFetch(input, init);
    });
    try {
      await h.renderLauncher();
      await h.editStudioSettings();
      await act(/** Fail a standalone manual save on ep1 so ep1:muse stays in unverifiedStudioModels. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      expect(ep1Calls).toBe(1);
      await act(/** Pick nemotronB (owned by colliding ep2) before Zero updates from nemotronA. */ async () => {
        fireEvent.change(screen.getByRole("combobox", { name: /^judge model/i }), { target: { value: nemotronB } });
      });
      await act(/** Launch must check both prefix-matched endpoints, find nemotronB on ep2, and submit. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      expect(ep2Calls).toBe(1);
      expect(h.submit).toHaveBeenCalledOnce();
    } finally {
      h.cleanup();
    }
  });

  it("launches when a prefix-only sibling read fails and another server confirms the alias", /** A 503 from a server fetched only for the shared prefix must not block a launch another server confirms. */ async () => {
    const collidingEndpointId = "1a2b3c4d-0000-4000-8000-000000000002";
    const nemotronA = "sh-1a2b3c4d-nemotron";
    const nemotronB = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({
      detailMode: "held",
      pick: "judge",
      initialJudgeAliases: [PREVIOUS_ALIAS, nemotronA, nemotronB],
      taskCount: 1,
    });
    const nemotronOld = {
      ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
      gateway_alias: nemotronA, harbor_model_name: `openai/${nemotronA}`, judge_certified: true,
    };
    const nemotronRenamed = {
      ...nemotronOld, gateway_alias: nemotronB, harbor_model_name: `openai/${nemotronB}`,
      judge_certified: true, load_options: { ...nemotronOld.load_options, gguf_variant: "Q8_0" },
    };
    const ep2Old = { ...h.oldDisplay, label: "Studio Colliding", models: [nemotronOld] };
    const ep2Renamed = { ...ep2Old, models: [nemotronRenamed] };
    h.zero.mockReturnValue([
      {
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: h.oldDisplay,
      },
      {
        endpointId: collidingEndpointId, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: ep2Old,
      },
    ]);
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Fail every read of the selected server, and confirm the alias from the sibling. */ (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        return Promise.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
      }
      if (url.endsWith(`/settings/endpoints/${collidingEndpointId}`) && init?.method === "GET") {
        return Promise.resolve(Response.json({
          ...ep2Renamed, endpoint_id: collidingEndpointId, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      return previousFetch(input, init);
    });
    try {
      await h.renderLauncher();
      await h.editStudioSettings();
      await act(/** Fail the standalone save so the selected server stays unverified. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      await act(/** Pick the alias the sibling owns before Zero shows it there. */ async () => {
        fireEvent.change(screen.getByRole("combobox", { name: /^judge model/i }), { target: { value: nemotronB } });
      });
      await act(/** Launch must submit once the sibling confirms the alias. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      expect(h.submit).toHaveBeenCalledOnce();
    } finally {
      h.cleanup();
    }
  });

  it("reads an unresolved alias again on Retry and still refuses while the feed lacks it", /** A finished read that still lacks the renamed alias must stay unverified for the next launch. */ async () => {
    const h = setupStudioHarness({
      detailMode: "held",
      pick: "judge",
      initialJudgeAliases: [PREVIOUS_ALIAS, CURRENT_ALIAS],
      taskCount: 1,
    });
    let detailCalls = 0;
    const held = Promise.withResolvers<Response>();
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Hold the save, then keep answering with the old alias. */ (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
        detailCalls += 1;
        if (detailCalls === 1) return held.promise;
        return Promise.resolve(Response.json({
          ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      }
      return previousFetch(input, init);
    });
    try {
      await h.renderLauncher();
      await h.editStudioSettings();
      await act(/** Start the save whose detail read the launch will join. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      await act(/** Select the renamed alias before the feed has it. */ async () => {
        fireEvent.change(screen.getByRole("combobox", { name: /^judge model/i }), { target: { value: CURRENT_ALIAS } });
      });
      await act(/** Launch waits on the held read. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      await act(/** The read finishes on the old alias, so the launch refuses. */ async () => {
        held.resolve(Response.json({
          ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
          last_seen_at: null, revoked_at: null, status: "connected",
        }));
      });
      expect(h.submit).not.toHaveBeenCalled();
      const callsAfterRefusal = detailCalls;
      await act(/** Retry while the feed still lacks the alias. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Retry launch" }));
      });
      expect(detailCalls).toBeGreaterThan(callsAfterRefusal);
      expect(h.submit).not.toHaveBeenCalled();
    } finally {
      held.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      h.cleanup();
    }
  });

  it("waits for a pending refresh of a Studio model that has no load options", /** A model present without load options still has to match a refresh recorded under its previous alias. */ async () => {
    const h = setupStudioHarness({
      detailMode: "held",
      pick: "judge",
      initialJudgeAliases: [PREVIOUS_ALIAS, CURRENT_ALIAS],
      taskCount: 1,
    });
    const renamedWithoutOptions = { ...h.oldModel, gateway_alias: CURRENT_ALIAS, load_options: null };
    h.zero.mockReturnValue([{
      endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
      status: "connected", lastSeenAt: null, label: null,
      display: { ...h.oldDisplay, models: [h.oldModel, renamedWithoutOptions] },
    }]);
    const held = Promise.withResolvers<Response>();
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", /** Hold the refresh started under the previous alias. */ (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") return held.promise;
      return previousFetch(input, init);
    });
    try {
      await h.renderLauncher();
      await h.editStudioSettings();
      await act(/** Save the previous alias so its refresh stays pending. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
      });
      await act(/** Select the alias the feed already shows, with no load options. */ async () => {
        fireEvent.change(screen.getByRole("combobox", { name: /^judge model/i }), { target: { value: CURRENT_ALIAS } });
      });
      await act(/** Launch must not submit while that refresh is unsettled. */ async () => {
        fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
      });
      expect(h.submit).not.toHaveBeenCalled();
    } finally {
      held.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
      h.cleanup();
    }
  });

  it("fetches a prefix collision that is only in the REST snapshot", /** An owner missing from the page list but present in the active REST cache is still read. */ async () => {
    const collidingEndpointId = "1a2b3c4d-0000-4000-8000-000000000002";
    const nemotronB = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const confirmed = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, label: "Studio Colliding", models: [{
        ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
        gateway_alias: nemotronB, harbor_model_name: `openai/${nemotronB}`, judge_certified: true,
      }],
      endpoint_id: collidingEndpointId, created_at: CREATED_AT, last_seen_at: null,
      revoked_at: null, status: "connected",
    }));
    const cached = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, label: "Studio Colliding", endpoint_id: collidingEndpointId,
      created_at: CREATED_AT, last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    const fetchEndpoint = vi.fn(/** Return the renamed alias from the REST-only server and the stale page server otherwise. */ async (endpointId: string) =>
      endpointId === collidingEndpointId ? confirmed : page);
    const save = createStudioSave();
    const verified = await verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build" }]],
      judgeBackend: "self-hosted",
      judgeModel: nemotronB,
      endpoints: [page],
      freshRestEndpoints: /** The active REST snapshot holds the colliding server the page list lacks. */ () => [cached],
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map(),
      save,
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint,
      applyEndpointDetail: /** Keep the fetched server so the alias check can see it. */ (current, launchSave) => {
        launchSave?.endpoints.set(current.id, current);
      },
    });
    expect(fetchEndpoint).toHaveBeenCalledWith(collidingEndpointId);
    expect(verified).toBe(true);
    h.cleanup();
  });

  it("launches when a prefix-only sibling is revoked and another server confirms the alias", /** A revoked server fetched only for the shared prefix must not block a launch another server confirms. */ async () => {
    const revokedEndpointId = "1a2b3c4d-0000-4000-8000-000000000002";
    const confirmingEndpointId = "1a2b3c4d-0000-4000-8000-000000000003";
    const nemotronB = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const renamed = {
      ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
      gateway_alias: nemotronB, harbor_model_name: `openai/${nemotronB}`, judge_certified: true,
    };
    /** Build endpoint details with optional revocation and the renamed alias. */
    const wire = (endpointId: string, { revoked = false, withAlias = false }: { revoked?: boolean; withAlias?: boolean }) => api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, label: "Studio Colliding", models: withAlias ? [renamed] : h.oldDisplay.models,
      endpoint_id: endpointId, created_at: CREATED_AT, last_seen_at: null,
      status: revoked ? "revoked" : "connected",
      revoked_at: revoked ? "2026-09-02T11:00:00Z" : null,
    }));
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    const fetchEndpoint = vi.fn(/** Serve the revoked sibling and the server that still has the alias. */ async (endpointId: string) => {
      if (endpointId === revokedEndpointId) return wire(revokedEndpointId, { revoked: true, withAlias: true });
      if (endpointId === confirmingEndpointId) return wire(confirmingEndpointId, { withAlias: true });
      return page;
    });
    const save = createStudioSave();
    const verified = await verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build" }]],
      judgeBackend: "self-hosted",
      judgeModel: nemotronB,
      endpoints: [page],
      freshRestEndpoints: /** Both colliding servers are in the active REST snapshot, not the page list. */ () => [
        wire(revokedEndpointId, {}),
        wire(confirmingEndpointId, {}),
      ],
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map(),
      save,
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint,
      applyEndpointDetail: /** Refuse a revoked server the way the launcher does, and keep the others. */ (current, launchSave) => {
        if (current.revokedAt) throw new Error("The Studio endpoint was revoked.");
        launchSave?.endpoints.set(current.id, current);
      },
    });
    expect(verified).toBe(true);
    h.cleanup();
  });

  it("keeps a real model named unresolved-alias when its alias is already in the snapshot", /** Prefix retry bookkeeping must not delete a server model that happens to use that id. */ async () => {
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, models: [{ ...h.oldModel, model_id: "unresolved-alias", gateway_alias: CURRENT_ALIAS }],
      endpoint_id: ENDPOINT_ID, created_at: CREATED_AT, last_seen_at: null,
      revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    const save = createStudioSave();
    await verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build" }]],
      judgeBackend: "self-hosted",
      judgeModel: CURRENT_ALIAS,
      endpoints: [page],
      freshRestEndpoints: /** No REST snapshot is active for this check. */ () => undefined,
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map(),
      save,
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint: /** Return the page server; the assertion is about the stored model. */ async () => page,
      applyEndpointDetail: /** Keep the fetched server so a direct model check can finish. */ (current, launchSave) => {
        launchSave?.endpoints.set(current.id, current);
      },
    });
    // Review finding shown invalid: the deletion lived in verify's model-id cleanup, which this
    // call runs. With that cleanup present the assertion was false. applyEndpointDetail does not
    // own that delete, and the alias is already in the snapshot because that is when the cleanup
    // used to drop the shared key.
    expect(unverified.has(`${ENDPOINT_ID}:unresolved-alias`)).toBe(true);
    h.cleanup();
  });

  it("refuses with the prefix-only read error when no server confirms the alias", /** A failed sibling read stays the refusal when every read lacks the renamed alias. */ async () => {
    const nemotronB = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    const readError = new Error("Could not read the Studio endpoint.");
    const checked = verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build" }]],
      judgeBackend: "self-hosted",
      judgeModel: nemotronB,
      endpoints: [page],
      freshRestEndpoints: /** No REST snapshot is active for this check. */ () => undefined,
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map(),
      save: createStudioSave(),
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint: /** Fail the prefix read so the refusal can keep that error. */ async () => { throw readError; },
      applyEndpointDetail: /** This check fails before a server is stored. */ () => undefined,
    });
    await expect(checked).rejects.toThrow("Could not read the Studio endpoint.");
    h.cleanup();
  });

  it("reports a selected server's read failure without waiting on a prefix sibling", /** A selected model read that already failed must surface while a prefix-only sibling is still pending. */ async () => {
    const siblingId = "1a2b3c4d-0000-4000-8000-000000000002";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, models: [{ ...h.oldModel, gateway_alias: CURRENT_ALIAS }],
      endpoint_id: ENDPOINT_ID, created_at: CREATED_AT, last_seen_at: null,
      revoked_at: null, status: "connected",
    }));
    const sibling = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: siblingId, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    let releaseSibling: (endpoint: ReturnType<typeof api.endpointFromWire>) => void = /** Hold the sibling until the assertion has run. */ () => undefined;
    const siblingGate = new Promise<ReturnType<typeof api.endpointFromWire>>(/** Capture the sibling release so the test can finish it. */ (resolve) => {
      releaseSibling = resolve;
    });
    const directError = new Error("Could not read the selected server.");
    const checked = verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build", providerModelId: "sh-1a2b3c4d-other" }]],
      judgeBackend: "self-hosted",
      judgeModel: CURRENT_ALIAS,
      endpoints: [page, sibling],
      freshRestEndpoints: /** No REST snapshot is active for this check. */ () => undefined,
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map([[siblingId, new Set(["sh-1a2b3c4d-other"])]]),
      save: createStudioSave(),
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint: /** Fail the selected server and leave the prefix sibling pending. */ async (endpointId: string) => {
        if (endpointId === ENDPOINT_ID) throw directError;
        return siblingGate;
      },
      applyEndpointDetail: /** This check fails before a server is stored. */ () => undefined,
    });
    const outcome = await Promise.race([
      checked.then(/** Record a launch that finished. */ () => "ok", /** Record the read failure. */ (error: unknown) => error),
      siblingGate.then(/** The sibling settled before the selected server's failure. */ () => "sibling" as const),
    ]);
    expect(outcome).toBeInstanceOf(Error);
    expect((outcome as Error).message).toBe("Could not read the selected server.");
    releaseSibling(sibling);
    h.cleanup();
  });

  it("keeps a missing alias marked when a later launch selects another model", /** Switching models must not forget an alias the feed still lacks. */ async () => {
    const missing = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const present = page.models[0]!.gatewayAlias;
    const marker = new Map<string, Set<string>>();
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    let fetches = 0;
    /** Return the page server and count the read. */
    const fetchEndpoint = async () => {
      fetches += 1;
      return page;
    };
    /** Run one launch check against the shared marker. */
    const launch = (judgeModel: string) => verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build" }]],
      judgeBackend: "self-hosted",
      judgeModel,
      endpoints: [page],
      freshRestEndpoints: /** No REST snapshot is active for this check. */ () => undefined,
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: marker,
      save: createStudioSave(),
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint,
      applyEndpointDetail: /** Keep the fetched server so a present alias can finish. */ (current, launchSave) => {
        launchSave?.endpoints.set(current.id, current);
      },
    });
    await expect(launch(missing)).rejects.toThrow("The Studio model is no longer available on this endpoint. Review the selection and retry launch.");
    expect(marker.has(ENDPOINT_ID)).toBe(true);
    unverified.clear();
    await launch(present);
    expect(marker.has(ENDPOINT_ID)).toBe(true);
    const before = fetches;
    await expect(launch(missing)).rejects.toThrow("The Studio model is no longer available on this endpoint. Review the selection and retry launch.");
    expect(fetches).toBeGreaterThan(before);
    h.cleanup();
  });

  it("launches once one server confirms the alias while a prefix sibling is still pending", /** A confirmed alias must not wait on a prefix-only read that has not settled. */ async () => {
    const siblingId = "1a2b3c4d-0000-4000-8000-000000000002";
    const missing = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const confirmed = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, models: [{
        ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
        gateway_alias: missing, harbor_model_name: `openai/${missing}`, judge_certified: true,
      }],
      endpoint_id: ENDPOINT_ID, created_at: CREATED_AT, last_seen_at: null,
      revoked_at: null, status: "connected",
    }));
    const sibling = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: siblingId, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    let releaseSibling: (endpoint: ReturnType<typeof api.endpointFromWire>) => void = /** Hold the sibling until the assertion has run. */ () => undefined;
    const siblingGate = new Promise<ReturnType<typeof api.endpointFromWire>>(/** Capture the sibling release so the test can finish it. */ (resolve) => {
      releaseSibling = resolve;
    });
    const checked = verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build" }]],
      judgeBackend: "self-hosted",
      judgeModel: missing,
      endpoints: [page, sibling],
      freshRestEndpoints: /** No REST snapshot is active for this check. */ () => undefined,
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map(),
      save: createStudioSave(),
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint: /** Confirm the selected server and leave the prefix sibling pending. */ async (endpointId: string) => {
        if (endpointId === siblingId) return siblingGate;
        return confirmed;
      },
      applyEndpointDetail: /** Keep the fetched server so the confirmed alias can finish the check. */ (current, launchSave) => {
        launchSave?.endpoints.set(current.id, current);
      },
    });
    const outcome = await Promise.race([
      checked.then(/** Record a launch that finished. */ (verified) => verified, /** Record a launch that refused. */ (error: unknown) => error),
      siblingGate.then(/** The sibling settled before the confirmed alias released the launch. */ () => "sibling" as const),
    ]);
    expect(outcome).toBe(true);
    releaseSibling(sibling);
    h.cleanup();
  });

  it("waits for every missing alias before it releases a prefix read", /** One confirmed alias must not refuse another alias whose server has not answered. */ async () => {
    const targetAlias = "sh-1a2b3c4d-target";
    const judgeAlias = "sh-2b3c4d5e-judge";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const other = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: ENDPOINT_B_ID, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    /** Build a server that lists one renamed alias. */
    const withAlias = (endpointId: string, alias: string) => api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, models: [{
        ...h.oldModel, gateway_alias: alias, harbor_model_name: `openai/${alias}`, judge_certified: true,
      }],
      endpoint_id: endpointId, created_at: CREATED_AT, last_seen_at: null,
      revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    recordUnverifiedStudioModel(unverified, ENDPOINT_B_ID, other.models[0]!);
    let releaseJudge: (endpoint: ReturnType<typeof api.endpointFromWire>) => void = /** Hold the judge server until the target read has been observed. */ () => undefined;
    const judgeGate = new Promise<ReturnType<typeof api.endpointFromWire>>(/** Capture the judge release so the test can finish it. */ (resolve) => {
      releaseJudge = resolve;
    });
    const checked = verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build", providerModelId: targetAlias }]],
      judgeBackend: "self-hosted",
      judgeModel: judgeAlias,
      endpoints: [page, other],
      freshRestEndpoints: /** No REST snapshot is active for this check. */ () => undefined,
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map(),
      save: createStudioSave(),
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint: /** Return the target alias now and hold the judge server. */ async (endpointId: string) => {
        if (endpointId === ENDPOINT_B_ID) return judgeGate;
        return withAlias(ENDPOINT_ID, targetAlias);
      },
      applyEndpointDetail: /** Keep the fetched server so a confirmed alias can finish the check. */ (current, launchSave) => {
        launchSave?.endpoints.set(current.id, current);
      },
    });
    let settled: unknown = "pending";
    const done = checked.then(/** Record a launch that finished. */ (verified) => { settled = verified; }, /** Record a launch that refused. */ (error: unknown) => { settled = error; });
    await new Promise<void>(/** Let the target read finish before the judge server answers. */ (resolve) => {
      let left = 30;
      /** Drain a fixed run of microtasks so an early refusal is visible. */
      const step = () => { left -= 1; if (left === 0) resolve(); else queueMicrotask(step); };
      queueMicrotask(step);
    });
    expect(settled).toBe("pending");
    releaseJudge(withAlias(ENDPOINT_B_ID, judgeAlias));
    await done;
    expect(settled).toBe(true);
    h.cleanup();
  });

  it("refuses with the prefix-only read error when a sibling answers without the alias", /** A server that answers without the alias is not a confirmation, so the failed read stays the refusal. */ async () => {
    const siblingId = "1a2b3c4d-0000-4000-8000-000000000002";
    const missing = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const sibling = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: siblingId, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    const readError = new Error("Could not read the Studio endpoint.");
    const checked = verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build" }]],
      judgeBackend: "self-hosted",
      judgeModel: missing,
      endpoints: [page, sibling],
      freshRestEndpoints: /** No REST snapshot is active for this check. */ () => undefined,
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map(),
      save: createStudioSave(),
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint: /** Fail the selected server and answer the sibling without the alias. */ async (endpointId: string) => {
        if (endpointId === siblingId) return sibling;
        throw readError;
      },
      applyEndpointDetail: /** Keep the fetched server so a missing alias stays unconfirmed. */ (current, launchSave) => {
        launchSave?.endpoints.set(current.id, current);
      },
    });
    await expect(checked).rejects.toThrow("Could not read the Studio endpoint.");
    h.cleanup();
  });

  it("waits for a selected model's read after a prefix sibling confirms another alias", /** A sibling confirmation must not release the launch while the selected server is still being read. */ async () => {
    const siblingId = "1a2b3c4d-0000-4000-8000-000000000002";
    const missing = "sh-1a2b3c4d-nemotron-q8";
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, models: [{ ...h.oldModel, gateway_alias: CURRENT_ALIAS }],
      endpoint_id: ENDPOINT_ID, created_at: CREATED_AT, last_seen_at: null,
      revoked_at: null, status: "connected",
    }));
    const sibling = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, endpoint_id: siblingId, created_at: CREATED_AT,
      last_seen_at: null, revoked_at: null, status: "connected",
    }));
    const siblingConfirmed = api.endpointFromWire(api.endpointWireSchema.parse({
      ...h.oldDisplay, models: [{
        ...h.oldModel, gateway_alias: missing, harbor_model_name: `openai/${missing}`, judge_certified: true,
      }],
      endpoint_id: siblingId, created_at: CREATED_AT, last_seen_at: null,
      revoked_at: null, status: "connected",
    }));
    const unverified = new Map<string, { endpointId: string; modelId: string; previousAliases: Set<string> }>();
    recordUnverifiedStudioModel(unverified, ENDPOINT_ID, page.models[0]!);
    let siblingCalls = 0;
    let releaseSelected: (endpoint: ReturnType<typeof api.endpointFromWire>) => void = /** Hold the selected server until the sibling confirmation has been observed. */ () => undefined;
    const selectedGate = new Promise<ReturnType<typeof api.endpointFromWire>>(/** Capture the selected-server release so the test can finish it. */ (resolve) => {
      releaseSelected = resolve;
    });
    const checked = verifyLaunchStudioRefreshes({
      groups: [[{ harness: "grok-build", providerModelId: missing }]],
      judgeBackend: "self-hosted",
      judgeModel: CURRENT_ALIAS,
      endpoints: [page, sibling],
      freshRestEndpoints: /** No REST snapshot is active for this check. */ () => undefined,
      saveModelSettings: /** This check reads the server and does not save settings. */ async () => undefined,
      pendingStudioRefreshes: new Set(),
      unverifiedStudioModels: unverified,
      unresolvedPrefixEndpoints: new Map([[siblingId, new Set([missing])]]),
      save: createStudioSave(),
      stale: /** The launch under check is still current. */ () => false,
      fetchEndpoint: /** Hold the selected server and return the missing alias from the sibling. */ async (endpointId: string) => {
        if (endpointId === ENDPOINT_ID) return selectedGate;
        siblingCalls += 1;
        return siblingConfirmed;
      },
      applyEndpointDetail: /** Keep the fetched server so a confirmed alias can finish the check. */ (current, launchSave) => {
        launchSave?.endpoints.set(current.id, current);
      },
    });
    let settled: unknown = "pending";
    const done = checked.then(/** Record a launch that finished. */ (verified) => { settled = verified; }, /** Record a launch that refused. */ (error: unknown) => { settled = error; });
    await new Promise<void>(/** Let the sibling answer before the selected server does. */ (resolve) => {
      let left = 30;
      /** Drain a fixed run of microtasks so an early release is visible. */
      const step = () => { left -= 1; if (left === 0) resolve(); else queueMicrotask(step); };
      queueMicrotask(step);
    });
    expect(siblingCalls).toBeGreaterThan(0);
    expect(settled).toBe("pending");
    releaseSelected(page);
    await done;
    expect(settled).toBe(true);
    h.cleanup();
  });
});

describe("shared Studio endpoint verification helpers", /** Direct unit checks for helpers shared by BenchmarkRunLauncher and TeamSetup. */ () => {
  /** Parse one synthetic endpoint fixture through the production wire schema. */
  const parseEndpoint = (wire: Record<string, unknown>) =>
    api.endpointFromWire(api.endpointWireSchema.parse({
      endpoint_id: ENDPOINT_ID,
      created_at: CREATED_AT,
      last_seen_at: null,
      revoked_at: null,
      status: "connected",
      ...wire,
    }));

  it("returns cached endpoints only when the query is active, settled, and uninvalidated", () => {
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const page = parseEndpoint(h.oldDisplay);
    const client = new QueryClient();
    const key = ["endpoints", "owner"];
    client.setQueryData(key, [page]);
    expect(freshStudioEndpoints(client, key, (rows) => rows)).toBeUndefined();
    const observer = new QueryObserver(client, { queryKey: key, queryFn: async () => [page] });
    const unsub = observer.subscribe(() => undefined);
    const query = client.getQueryCache().find({ queryKey: key, exact: true })!;
    query.setState({ status: "success", fetchStatus: "idle", isInvalidated: false, data: [page] });
    expect(freshStudioEndpoints(client, key, (rows) => rows)).toEqual([page]);
    query.setState({ isInvalidated: true });
    expect(freshStudioEndpoints(client, key, (rows) => rows)).toBeUndefined();
    unsub();
    h.cleanup();
  });

  it("refuses revoked endpoints and sets save.rekeyed only when rekeyAliases reports a matching selection", () => {
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const previous = parseEndpoint(h.oldDisplay);
    const rotated = parseEndpoint({
      ...h.oldDisplay,
      models: [{ ...h.oldModel, gateway_alias: CURRENT_ALIAS, harbor_model_name: `openai/${CURRENT_ALIAS}` }],
    });
    const revoked = parseEndpoint({ ...h.oldDisplay, revoked_at: CREATED_AT });
    const unverified = new Map<string, SupersededStudioRefresh>();
    const remembered: string[] = [];

    expect(() => applyStudioEndpointDetail({
      current: revoked,
      save: createStudioSave(),
      modelsToReconcile: [],
      endpoints: [previous],
      unverifiedStudioModels: unverified,
      rememberAlias: () => undefined,
      rekeyAliases: () => false,
    })).toThrow("The Studio endpoint was revoked.");

    const unmatchedSave = createStudioSave();
    applyStudioEndpointDetail({
      current: rotated,
      save: unmatchedSave,
      modelsToReconcile: [{ modelId: previous.models[0]!.modelId, liveModel: previous.models[0]!, extraPreviousAliases: [], requirePresent: true }],
      endpoints: [previous],
      unverifiedStudioModels: unverified,
      rememberAlias: (_endpoint, live) => remembered.push(live.gatewayAlias),
      rekeyAliases: () => false,
    });
    expect(remembered).toEqual([PREVIOUS_ALIAS]);
    expect(unmatchedSave.rekeyed).toBe(false);

    const matchedSave = createStudioSave();
    applyStudioEndpointDetail({
      current: rotated,
      save: matchedSave,
      modelsToReconcile: [{ modelId: previous.models[0]!.modelId, liveModel: previous.models[0]!, extraPreviousAliases: [], requirePresent: true }],
      endpoints: [previous],
      unverifiedStudioModels: unverified,
      rememberAlias: () => undefined,
      rekeyAliases: (aliases) => aliases.get(PREVIOUS_ALIAS) === CURRENT_ALIAS,
    });
    expect(matchedSave.rekeyed).toBe(true);
    h.cleanup();
  });

  it("suppresses stale refreshes when selection switches or unmounts during read resolve or reject", async () => {
    const h = setupStudioHarness({ detailMode: "immediate", pick: "judge", taskCount: 1 });
    const previous = parseEndpoint(h.oldDisplay);
    const save = createStudioSave();
    const unverified = new Map<string, SupersededStudioRefresh>();
    const pending = new Set<PendingStudioRefresh>();
    let stale = false;
    const applied = vi.fn();

    await refreshStudioEndpointSettings({
      endpointId: ENDPOINT_ID,
      selectedModel: previous.models[0]!,
      endpoints: [previous],
      isMounted: () => true,
      isSelectionStale: () => stale,
      freshRestEndpoints: () => undefined,
      fetchEndpoint: async () => {
        stale = true;
        return previous;
      },
      studioSave: { current: save },
      pendingStudioRefreshes: pending,
      unverifiedStudioModels: unverified,
      applyEndpointDetail: applied,
    });
    expect(applied).not.toHaveBeenCalled();
    expect(save.superseded.size).toBe(1);
    expect(unverified.size).toBe(1);
    expect(pending.size).toBe(0);

    stale = false;
    const failedSave = createStudioSave();
    const failedUnverified = new Map<string, SupersededStudioRefresh>();
    await refreshStudioEndpointSettings({
      endpointId: ENDPOINT_ID,
      selectedModel: previous.models[0]!,
      endpoints: [previous],
      isMounted: () => true,
      isSelectionStale: () => stale,
      freshRestEndpoints: () => undefined,
      fetchEndpoint: async () => {
        stale = true;
        throw new Error("boom");
      },
      studioSave: { current: failedSave },
      pendingStudioRefreshes: pending,
      unverifiedStudioModels: failedUnverified,
      applyEndpointDetail: applied,
    });
    expect(failedSave.failedRefreshes.size).toBe(0);
    expect(failedSave.superseded.size).toBe(1);
    expect(failedUnverified.size).toBe(1);
    expect(pending.size).toBe(0);
    h.cleanup();
  });
});
