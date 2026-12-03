import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, ModelEndpoint } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";
import * as api from "@/data/client";
import { queryKeys } from "@/data/hooks";
import * as personNamesApi from "@/data/person-names-client";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as runGroupsApi from "@/data/run-groups-client";
import { datasetSource } from "@/data/run-groups-client";
import * as skillOverlaysApi from "@/data/skill-overlays-client";
import { readLaunchDraft, writeLaunchDraft } from "@/lib/launch-draft";

import { BenchmarkRunLauncher } from "./benchmark-run-launcher";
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

    it("reconciles every superseded model sharing one endpoint before releasing a joined launch", /** Two superseded models on one endpoint must both be re-verified so the second model's rename cannot escape submission. */ async () => {
      const nemotronA = "sh-1a2b3c4d-nemotron";
      const nemotronB = "sh-1a2b3c4d-nemotron-q8";
      const h = setupStudioHarness({ detailMode: "held", pick: "target", taskCount: 2 });
      const nemotronOld = {
        ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
        gateway_alias: nemotronA, harbor_model_name: `openai/${nemotronA}`,
      };
      const nemotronNew = {
        ...nemotronOld, gateway_alias: nemotronB, harbor_model_name: `openai/${nemotronB}`,
        context_length: 64000, load_options: { ...nemotronOld.load_options, context_length: 64000, gguf_variant: "Q8_0" },
      };
      const twoModelOld = { ...h.oldDisplay, models: [h.oldModel, nemotronOld] };
      // First model (muse) stays on PREVIOUS_ALIAS; only the second model (nemotron) renames.
      const twoModelNext = { ...h.oldDisplay, models: [h.oldModel, nemotronNew] };
      h.zero.mockReturnValue([{
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: twoModelOld,
      }]);
      const selfHostedModels = {
        state: "gateway_proven" as const, freshness: "fresh" as const, choices: [PREVIOUS_ALIAS, nemotronA, nemotronB],
        models: [PREVIOUS_ALIAS, nemotronA, nemotronB].map(/** Build self-hosted roster row. */ (alias) => ({
          providerModelId: alias, harborModelName: `openai/${alias}`, displayName: alias.includes("nemotron") ? "Nemotron" : "MUSE",
          contextLength: 4096, inputModalities: ["text"], outputModalities: ["text"],
          supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
        })),
      };
      stubAgentRoster({
        items: [{
          ...gatewayOnlyEntry(),
          harnessVersions: { versions: ["1.0.0", "0.9.0"], newestVersion: "1.0.0", syncedAt: "2026-10-07T10:00:00Z" },
          selfHostedModels,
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
      const held1 = Promise.withResolvers<Response>();
      const held2 = Promise.withResolvers<Response>();
      let detailCalls = 0;
      const previousFetch = globalThis.fetch;
      vi.stubGlobal("fetch", /** Hold both selection A detail GETs and return the second model's rename on replay. */ (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
          detailCalls += 1;
          if (detailCalls === 1) return held1.promise;
          if (detailCalls === 2) return held2.promise;
          return Promise.resolve(Response.json({
            ...twoModelNext, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
            last_seen_at: null, revoked_at: null, status: "connected",
          }));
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
        fireEvent.change(ctxInputs[1]!, { target: { value: "128000" } });
        fireEvent.change(variantInputs[1]!, { target: { value: "Q8_0" } });
        const saveButtons = screen.getAllByRole("button", { name: "Save settings" });
        await act(/** Start both manual saves on selection A with owner detail held. */ async () => {
          fireEvent.click(saveButtons[0]!);
          fireEvent.click(saveButtons[1]!);
        });
        expect(detailCalls).toBe(2);
        view.rerender(
          <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor"
            taskSelection={selectionB} totalTaskCount={2} selectedTaskCount={1} />,
        );
        await act(/** Launch selection B to join both in-flight saves. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        await act(/** Fail selection A's first detail GET (muse) before the second (nemotron) so muse leads save.superseded. */ async () => {
          held1.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        });
        await act(/** Now fail selection A's second detail GET (nemotron) so selection B replays both models. */ async () => {
          held2.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        });
        expect(detailCalls).toBe(3);
        expect(h.submit).not.toHaveBeenCalled();
        expect(submitCompare).not.toHaveBeenCalled();
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
        expect(readLaunchDraft(h.slot)?.targets.map(/** Extract target aliases. */ (t) => t.providerModelId)).toEqual([PREVIOUS_ALIAS, nemotronB]);
        // Second model's handoff must also be recorded so its rebound editor reflects server-confirmed 64000 while Zero still shows nemotronA.
        expect(screen.getAllByLabelText("Context length")[1]).toHaveValue(64000);
      } finally {
        held1.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
        held2.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
        h.cleanup();
      }
    });

    it("waits for an older pending detail read after the feed drops the model and refuses launch", /** Launch must await unmounted-editor refreshes and fail when a superseded model disappears from the endpoint. */ async () => {
      const h = setupStudioHarness({ detailMode: "held", pick: "target", taskCount: 2 });
      const held1 = Promise.withResolvers<Response>();
      let detailCalls = 0;
      const emptyDisplay = { ...h.oldDisplay, models: [] };
      const previousFetch = globalThis.fetch;
      vi.stubGlobal("fetch", /** Hold selection A's detail GET and return an empty model list on fresh verification. */ (input: RequestInfo | URL, init?: RequestInit) => {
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
      const selectionB = { mode: "subset" as const, taskIds: [h.corpusTasks[1]!.id] };
      try {
        const view = await h.renderLauncher({ taskSelection: selectionA, totalTaskCount: 2, selectedTaskCount: 1 });
        await h.editStudioSettings();
        await act(/** Start manual save on selection A with detail held. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
        });
        expect(detailCalls).toBe(1);
        // Zero feed drops the model so its settings editor unmounts before selection B launches.
        h.zero.mockReturnValue([{
          endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
          status: "connected", lastSeenAt: null, label: null, display: emptyDisplay,
        }]);
        view.rerender(
          <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor"
            taskSelection={selectionB} totalTaskCount={2} selectedTaskCount={1} />,
        );
        await act(/** Click Launch on selection B while selection A's unmounted-editor detail is still pending. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        expect(h.submit).not.toHaveBeenCalled();
        await act(/** Fail selection A's pending detail so launch B verifies against fresh detail and refuses the missing model. */ async () => {
          held1.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        });
        expect(detailCalls).toBe(2);
        expect(h.submit).not.toHaveBeenCalled();
        expect(screen.getByText(/Studio model is no longer available/)).toBeVisible();
      } finally {
        held1.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
        h.cleanup();
      }
    });

    it("fetches fresh detail after an earlier model's launch save instead of reusing its pre-rename snapshot", /** Replay must read fresh endpoint detail rather than a snapshot cached by another model's earlier save. */ async () => {
      const nemotronA = "sh-1a2b3c4d-nemotron";
      const nemotronB = "sh-1a2b3c4d-nemotron-q8";
      const h = setupStudioHarness({ detailMode: "held", pick: "target", taskCount: 2 });
      const nemotronOld = {
        ...h.oldModel, model_id: "nemotron", display_name: "Nemotron",
        gateway_alias: nemotronA, harbor_model_name: `openai/${nemotronA}`,
      };
      const nemotronNew = {
        ...nemotronOld, gateway_alias: nemotronB, harbor_model_name: `openai/${nemotronB}`,
        context_length: 64000, load_options: { ...nemotronOld.load_options, context_length: 64000, gguf_variant: "Q8_0" },
      };
      const twoModelOld = { ...h.oldDisplay, models: [h.oldModel, nemotronOld] };
      const twoModelNext = { ...h.oldDisplay, models: [h.oldModel, nemotronNew] };
      h.zero.mockReturnValue([{
        endpointId: ENDPOINT_ID, userId: "dev-contributor", createdAt: Date.parse(CREATED_AT), revokedAt: null,
        status: "connected", lastSeenAt: null, label: null, display: twoModelOld,
      }]);
      const selfHostedModels = {
        state: "gateway_proven" as const, freshness: "fresh" as const, choices: [PREVIOUS_ALIAS, nemotronA, nemotronB],
        models: [PREVIOUS_ALIAS, nemotronA, nemotronB].map(/** Build self-hosted roster row. */ (alias) => ({
          providerModelId: alias, harborModelName: `openai/${alias}`, displayName: alias.includes("nemotron") ? "Nemotron" : "MUSE",
          contextLength: 4096, inputModalities: ["text"], outputModalities: ["text"],
          supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
        })),
      };
      stubAgentRoster({
        items: [{
          ...gatewayOnlyEntry(),
          harnessVersions: { versions: ["1.0.0", "0.9.0"], newestVersion: "1.0.0", syncedAt: "2026-10-07T10:00:00Z" },
          selfHostedModels,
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
      const nemotronHeld = Promise.withResolvers<Response>();
      let detailCalls = 0;
      const previousFetch = globalThis.fetch;
      vi.stubGlobal("fetch", /** Hold nemotron's selection-A detail, serve pre-rename detail to muse's launch save, then serve nemotronB on replay. */ (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith(`/settings/endpoints/${ENDPOINT_ID}`) && init?.method === "GET") {
          detailCalls += 1;
          if (detailCalls === 1) return nemotronHeld.promise;
          const display = detailCalls === 2 ? twoModelOld : twoModelNext;
          return Promise.resolve(Response.json({
            ...display, endpoint_id: ENDPOINT_ID, created_at: CREATED_AT,
            last_seen_at: null, revoked_at: null, status: "connected",
          }));
        }
        return previousFetch(input, init);
      });
      const selectionA = { mode: "subset" as const, taskIds: [h.corpusTasks[0]!.id] };
      const selectionB = { mode: "subset" as const, taskIds: [h.corpusTasks[1]!.id] };
      try {
        const view = await h.renderLauncher({ taskSelection: selectionA, totalTaskCount: 2, selectedTaskCount: 1 });
        const ctxInputs = await screen.findAllByLabelText("Context length");
        const variantInputs = screen.getAllByLabelText("GGUF variant");
        fireEvent.change(ctxInputs[1]!, { target: { value: "128000" } });
        fireEvent.change(variantInputs[1]!, { target: { value: "Q8_0" } });
        await act(/** Start manual save only on nemotron under selection A with detail held. */ async () => {
          fireEvent.click(screen.getAllByRole("button", { name: "Save settings" })[1]!);
        });
        expect(detailCalls).toBe(1);
        view.rerender(
          <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor"
            taskSelection={selectionB} totalTaskCount={2} selectedTaskCount={1} />,
        );
        fireEvent.change(screen.getAllByLabelText("Context length")[0]!, { target: { value: "128000" } });
        await act(/** Launch selection B so muse finishes its own save first (caching twoModelOld), then waits on nemotron. */ async () => {
          fireEvent.click(screen.getByRole("button", { name: "Launch run group" }));
        });
        expect(detailCalls).toBe(2);
        await act(/** Fail nemotron's selection-A detail so replay fetches fresh detail #3 containing nemotronB. */ async () => {
          nemotronHeld.resolve(Response.json({ detail: "Could not read the Studio endpoint." }, { status: 503 }));
        });
        expect(detailCalls).toBe(3);
        expect(submitCompare).not.toHaveBeenCalled();
        expect(screen.getByText(/Model variant updated/)).toBeVisible();
        expect(readLaunchDraft(h.slot)?.targets.map(/** Extract target aliases. */ (t) => t.providerModelId)).toEqual([PREVIOUS_ALIAS, nemotronB]);
      } finally {
        nemotronHeld.resolve(Response.json({ detail: "cleanup" }, { status: 503 }));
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
