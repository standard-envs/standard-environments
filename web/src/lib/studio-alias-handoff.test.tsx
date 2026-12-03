import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { ModelEndpoint } from "@/contracts";
import { endpointFromWire, endpointWireSchema } from "@/data/client";
import {
  emptyStudioAliasHandoffState,
  observeStudioAliasHandoff,
  reconcileStudioAliasHandoff,
  recordStudioAliasHandoff,
  type StudioAliasHandoffState,
} from "./studio-alias-handoff-machine";
import { useStudioAliasHandoff } from "./use-studio-alias-handoff";

/** Build one owned Studio endpoint with configurable alias, identity, context length, certification, and revocation. */
function studioEndpoint(
  alias: string,
  options: {
    endpointId?: string;
    modelId?: string;
    contextLength?: number;
    judgeCertified?: boolean;
    revokedAt?: string | null;
    loadOptions?: boolean;
    emptyModels?: boolean;
  } = {},
): ModelEndpoint {
  const {
    endpointId = "1a2b3c4d-0000-4000-8000-000000000001",
    modelId = "muse",
    contextLength = 4096,
    judgeCertified = false,
    revokedAt = null,
    loadOptions = true,
    emptyModels = false,
  } = options;
  return endpointFromWire(endpointWireSchema.parse({
    endpoint_id: endpointId,
    label: "Studio",
    access: "relay",
    server_kind: "unsloth_studio",
    created_at: "2026-09-02T10:00:00Z",
    revoked_at: revokedAt,
    public_url: null,
    relay_port: null,
    has_upstream_key: false,
    anthropic_dialect: true,
    last_probe_at: null,
    last_seen_at: null,
    status: revokedAt ? "revoked" : "connected",
    models: emptyModels
      ? []
      : [{
        model_id: modelId,
        display_name: "MUSE",
        gateway_alias: alias,
        harbor_model_name: `openai/${alias}`,
        supports_tools: true,
        supports_vision: false,
        supports_reasoning: null,
        loaded: true,
        context_length: contextLength,
        quantization: "Q4_K_M",
        judge_certified: judgeCertified,
        judge_certified_at: null,
        judge_certification_reason: null,
        seen_at: "2026-09-02T10:00:00Z",
        disappeared_at: null,
        parallel_slots: 1,
        load_options: loadOptions
          ? {
            native_context_length: 128000,
            context_length: contextLength,
            parallel_slots: 1,
            gguf_variant: "Q4_K_M",
            speculative_decoding: null,
            server_build: null,
          }
          : null,
      }],
  }));
}

/** Verify state-machine invariants I1–I3 on any resulting state. */
function assertStateInvariants(state: StudioAliasHandoffState) {
  const seenKeys = new Set<string>();
  for (const entry of state.entries) {
    const key = `${entry.endpointId}:${entry.modelId}`;
    expect(seenKeys.has(key)).toBe(false);
    seenKeys.add(key);
    expect(entry.model.loadOptions).not.toBeNull();
    expect(entry.supersededAliases.length).toBeGreaterThan(0);
    expect(new Set(entry.supersededAliases).size).toBe(entry.supersededAliases.length);
    expect(entry.supersededAliases).not.toContain(entry.model.gatewayAlias);
  }
}

const SCOPE = "owner:scope-1";
const EP_A = studioEndpoint("alias-a", { contextLength: 4096, judgeCertified: true });
const EP_A_SAVED = studioEndpoint("alias-a", { contextLength: 32768, judgeCertified: false });
const EP_B = studioEndpoint("alias-b", { contextLength: 128000, judgeCertified: false });
const EP_B_REFRESHED = studioEndpoint("alias-b", { contextLength: 65536, judgeCertified: true });
const EP_C = studioEndpoint("alias-c", { contextLength: 64000, judgeCertified: false });
const EP_D = studioEndpoint("alias-d", { contextLength: 16384, judgeCertified: true });
const EP_REVOKED = studioEndpoint("alias-a", { revokedAt: "2026-09-02T11:00:00Z" });
const EP_NON_STUDIO = studioEndpoint("alias-a", { loadOptions: false });
const EP_NO_MODEL = studioEndpoint("alias-a", { emptyModels: true });

const IDLE = emptyStudioAliasHandoffState(SCOPE);
const BRIDGING_A_TO_B = recordStudioAliasHandoff(IDLE, EP_B, EP_A.models[0]);
const BRIDGING_AB_TO_C = recordStudioAliasHandoff(BRIDGING_A_TO_B, EP_C, EP_B.models[0]);

interface TransitionCase {
  readonly id: string;
  readonly state: StudioAliasHandoffState;
  readonly run: (state: StudioAliasHandoffState) => StudioAliasHandoffState;
  readonly expectedEntries: readonly { readonly supersededAliases: readonly string[]; readonly targetAlias: string; readonly contextLength: number }[];
  readonly expectSameRef?: boolean;
  readonly reconcileInput?: readonly ModelEndpoint[];
  readonly expectedReconciledAlias?: string;
}

const TRANSITION_CASES: readonly TransitionCase[] = [
  {
    id: "T1: Idle + SAVE_CONFIRMED(revoked) -> Idle no-op",
    state: IDLE,
    run: /** Ignore revoked owner detail while idle. */ (s) => recordStudioAliasHandoff(s, EP_REVOKED, EP_A.models[0]),
    expectedEntries: [],
    expectSameRef: true,
  },
  {
    id: "T1b: Idle + SAVE_CONFIRMED(non-Studio) -> Idle no-op",
    state: IDLE,
    run: /** Ignore non-Studio model without loadOptions while idle. */ (s) => recordStudioAliasHandoff(s, EP_NON_STUDIO, EP_A.models[0]),
    expectedEntries: [],
    expectSameRef: true,
  },
  {
    id: "T2: Idle + SAVE_CONFIRMED(same alias A->A') -> Idle no-op",
    state: IDLE,
    run: /** Keep live feed authoritative on an ordinary same-alias save. */ (s) => recordStudioAliasHandoff(s, EP_A_SAVED, EP_A.models[0]),
    expectedEntries: [],
    expectSameRef: true,
  },
  {
    id: "T3: Idle + SAVE_CONFIRMED(new alias A->B) -> Bridging([A], B)",
    state: IDLE,
    run: /** Start bridging A -> B. */ (s) => recordStudioAliasHandoff(s, EP_B, EP_A.models[0]),
    expectedEntries: [{ supersededAliases: ["alias-a"], targetAlias: "alias-b", contextLength: 128000 }],
    reconcileInput: [EP_A],
    expectedReconciledAlias: "alias-b",
  },
  {
    id: "T4: Bridging + SAVE_CONFIRMED(revoked) -> Idle",
    state: BRIDGING_A_TO_B,
    run: /** Retire an active handoff when detail reports revocation. */ (s) => recordStudioAliasHandoff(s, EP_REVOKED, EP_B.models[0]),
    expectedEntries: [],
  },
  {
    id: "T4b: Bridging + SAVE_CONFIRMED(non-Studio/removed model) -> Idle",
    state: BRIDGING_A_TO_B,
    run: /** Retire an active handoff when detail lacks loadOptions. */ (s) => recordStudioAliasHandoff(s, EP_NON_STUDIO, EP_B.models[0]),
    expectedEntries: [],
  },
  {
    id: "T5: Bridging([A], B) + SAVE_CONFIRMED(same alias B->B') -> Bridging([A], B')",
    state: BRIDGING_A_TO_B,
    run: /** Refresh confirmed facts while preserving superseded alias A. */ (s) => recordStudioAliasHandoff(s, EP_B_REFRESHED, EP_B.models[0]),
    expectedEntries: [{ supersededAliases: ["alias-a"], targetAlias: "alias-b", contextLength: 65536 }],
    reconcileInput: [EP_A],
    expectedReconciledAlias: "alias-b",
  },
  {
    id: "T6: Bridging([A], B) + SAVE_CONFIRMED(chained B->C) -> Bridging([A, B], C)",
    state: BRIDGING_A_TO_B,
    run: /** Chain superseded aliases so both A and intermediate B bridge to C. */ (s) => recordStudioAliasHandoff(s, EP_C, EP_B.models[0]),
    expectedEntries: [{ supersededAliases: ["alias-a", "alias-b"], targetAlias: "alias-c", contextLength: 64000 }],
    reconcileInput: [EP_B],
    expectedReconciledAlias: "alias-c",
  },
  {
    id: "T7a: Bridging([A], B) + SAVE_CONFIRMED(round-trip B->A) -> Bridging([B], A) (never contains A)",
    state: BRIDGING_A_TO_B,
    run: /** Exclude target A from supersededAliases so live A immediately retires on OBSERVE. */ (s) => recordStudioAliasHandoff(s, EP_A_SAVED, EP_B.models[0]),
    expectedEntries: [{ supersededAliases: ["alias-b"], targetAlias: "alias-a", contextLength: 32768 }],
    reconcileInput: [EP_A],
    expectedReconciledAlias: "alias-a",
  },
  {
    id: "T7b: Bridging([A, B], C) + SAVE_CONFIRMED(partial round-trip C->B) -> Bridging([A, C], B)",
    state: BRIDGING_AB_TO_C,
    run: /** Keep A and C superseded while excluding target B. */ (s) => recordStudioAliasHandoff(s, EP_B_REFRESHED, EP_C.models[0]),
    expectedEntries: [{ supersededAliases: ["alias-a", "alias-c"], targetAlias: "alias-b", contextLength: 65536 }],
    reconcileInput: [EP_C],
    expectedReconciledAlias: "alias-b",
  },
  {
    id: "T8: Bridging + OBSERVE(different owner/selection scope) -> Idle",
    state: BRIDGING_AB_TO_C,
    run: /** Clear every entry when owner or controlled selection scope changes. */ (s) => observeStudioAliasHandoff(s, [EP_A], ["alias-c"], "owner:scope-2"),
    expectedEntries: [],
  },
  {
    id: "T9a: Bridging + OBSERVE(revoked endpoint) -> Idle",
    state: BRIDGING_AB_TO_C,
    run: /** Retire when live endpoint is revoked. */ (s) => observeStudioAliasHandoff(s, [EP_REVOKED], ["alias-c"], SCOPE),
    expectedEntries: [],
  },
  {
    id: "T9b: Bridging + OBSERVE(endpoint removed) -> Idle",
    state: BRIDGING_AB_TO_C,
    run: /** Retire when live endpoint leaves the list. */ (s) => observeStudioAliasHandoff(s, [], ["alias-c"], SCOPE),
    expectedEntries: [],
  },
  {
    id: "T9c: Bridging + OBSERVE(model removed) -> Idle",
    state: BRIDGING_AB_TO_C,
    run: /** Retire when live model leaves the endpoint. */ (s) => observeStudioAliasHandoff(s, [EP_NO_MODEL], ["alias-c"], SCOPE),
    expectedEntries: [],
  },
  {
    id: "T9d: Bridging + OBSERVE(live model loses Studio loadOptions) -> Idle",
    state: BRIDGING_AB_TO_C,
    run: /** Retire when live model stays present but drops Studio loadOptions. */ (s) => observeStudioAliasHandoff(s, [EP_NON_STUDIO], ["alias-c"], SCOPE),
    expectedEntries: [],
    reconcileInput: [EP_A],
    expectedReconciledAlias: "alias-a",
  },
  {
    id: "T10: Bridging + OBSERVE(deselected) -> Idle",
    state: BRIDGING_AB_TO_C,
    run: /** Retire when neither target nor any superseded alias is selected. */ (s) => observeStudioAliasHandoff(s, [EP_A], ["other-model"], SCOPE),
    expectedEntries: [],
  },
  {
    id: "T11a: Bridging([A, B], C) + OBSERVE(feed caught up to C) -> Idle",
    state: BRIDGING_AB_TO_C,
    run: /** Retire once live feed reaches C. */ (s) => observeStudioAliasHandoff(s, [EP_C], ["alias-c"], SCOPE),
    expectedEntries: [],
  },
  {
    id: "T11b: Bridging([A, B], C) + OBSERVE(feed moved to unrelated D) -> Idle",
    state: BRIDGING_AB_TO_C,
    run: /** Retire once live feed moves to an unrelated external alias D. */ (s) => observeStudioAliasHandoff(s, [EP_D], ["alias-c"], SCOPE),
    expectedEntries: [],
  },
  {
    id: "T11c: Bridging([B], A) + OBSERVE(feed already on A after A->B->A) -> Idle",
    state: recordStudioAliasHandoff(BRIDGING_A_TO_B, EP_A_SAVED, EP_B.models[0]),
    run: /** Retire round-trip immediately when feed shows A. */ (s) => observeStudioAliasHandoff(s, [EP_A], ["alias-a"], SCOPE),
    expectedEntries: [],
  },
  {
    id: "T12a: Bridging([A, B], C) + OBSERVE(live on intermediate B, selected C) -> stays Bridging (same ref)",
    state: BRIDGING_AB_TO_C,
    run: /** Retain C across intermediate B feed publication with stable state reference. */ (s) => observeStudioAliasHandoff(s, [EP_B], ["alias-c"], SCOPE),
    expectedEntries: [{ supersededAliases: ["alias-a", "alias-b"], targetAlias: "alias-c", contextLength: 64000 }],
    expectSameRef: true,
    reconcileInput: [EP_B],
    expectedReconciledAlias: "alias-c",
  },
  {
    id: "T12b: Bridging([A, B], C) + OBSERVE(live on A, pre-rekey selected B) -> stays Bridging (same ref)",
    state: BRIDGING_AB_TO_C,
    run: /** Retain C during pre-rekey render while superseded alias B is still selected. */ (s) => observeStudioAliasHandoff(s, [EP_A], ["alias-b"], SCOPE),
    expectedEntries: [{ supersededAliases: ["alias-a", "alias-b"], targetAlias: "alias-c", contextLength: 64000 }],
    expectSameRef: true,
    reconcileInput: [EP_A],
    expectedReconciledAlias: "alias-c",
  },
];

describe("studio-alias-handoff-machine transition table", /** Verify every (state, event) transition and invariant. */ () => {
  it.each(TRANSITION_CASES)("$id", /** Execute one state-machine transition row and assert invariants and projection. */ (row) => {
    const next = row.run(row.state);
    assertStateInvariants(next);
    if (row.expectSameRef) expect(next).toBe(row.state);
    expect(
      next.entries.map(/** Project entries to assertion shape. */ (entry) => ({
        supersededAliases: entry.supersededAliases,
        targetAlias: entry.model.gatewayAlias,
        contextLength: entry.model.contextLength,
      })),
    ).toEqual(row.expectedEntries);
    if (row.reconcileInput && row.expectedReconciledAlias) {
      const projected = reconcileStudioAliasHandoff(next, row.reconcileInput);
      expect(projected[0]?.models[0]?.gatewayAlias).toBe(row.expectedReconciledAlias);
    }
  });

  it("R1/R2: reconcileStudioAliasHandoff skips revoked endpoints, non-Studio models, and non-superseded aliases", /** Cover reconcile projection guards directly. */ () => {
    const rows = [EP_A];
    expect(reconcileStudioAliasHandoff(IDLE, rows)).toBe(rows);
    expect(reconcileStudioAliasHandoff(BRIDGING_AB_TO_C, [EP_REVOKED])[0]).toBe(EP_REVOKED);
    expect(reconcileStudioAliasHandoff(BRIDGING_AB_TO_C, [EP_NON_STUDIO])[0]).toBe(EP_NON_STUDIO);
    expect(reconcileStudioAliasHandoff(BRIDGING_AB_TO_C, [EP_D])[0]).toBe(EP_D);
  });
});

describe("useStudioAliasHandoff round-trip and chained regressions (STA-322)", /** Named tests for STA-322 items 1 and 2. */ () => {
  it("retires the handoff after an A -> B -> A round-trip so later live facts reach the editor and judge check", /** Item 1: returning to the feed alias must retire the handoff instead of wedging on the detail snapshot. */ () => {
    const liveA = studioEndpoint("alias-a", { contextLength: 4096, judgeCertified: false });
    const detailB = studioEndpoint("alias-b", { contextLength: 128000, judgeCertified: false });
    const detailA = studioEndpoint("alias-a", { contextLength: 4096, judgeCertified: false });
    const certifiedLiveA = studioEndpoint("alias-a", { contextLength: 32768, judgeCertified: true });

    const { result, rerender } = renderHook(
      /** Observe handoff across A -> B -> A while feed stays on A then updates A live. */
      ({ rows, aliases }) => useStudioAliasHandoff(rows, aliases, "owner:scope"),
      { initialProps: { rows: [liveA], aliases: ["alias-a"] } },
    );

    act(/** Save 1 moves A -> B while feed still shows A. */ () => {
      result.current.remember(detailB, liveA.models[0]);
    });
    rerender({ rows: [liveA], aliases: ["alias-b"] });
    expect(result.current.endpoints[0].models[0]).toEqual(detailB.models[0]);

    act(/** Save 2 returns B -> A and rekeys selection to A in the same React batch (as refreshStudioSettings does). */ () => {
      result.current.remember(detailA, detailB.models[0]);
      rerender({ rows: [liveA], aliases: ["alias-a"] });
    });

    // Later live feed update on A (judge certification + context change) must flow through.
    rerender({ rows: [certifiedLiveA], aliases: ["alias-a"] });
    expect(result.current.endpoints[0].models[0]).toEqual(certifiedLiveA.models[0]);
    expect(result.current.endpoints[0].models[0].judgeCertified).toBe(true);
    expect(result.current.reconcile([certifiedLiveA])[0].models[0].judgeCertified).toBe(true);
  });

  it("bridges A -> B -> C -> B while feed lags at A or delayed C and retires once feed reaches B", /** Partial round-trip must not wedge on B when feed catches up. */ () => {
    const liveA = studioEndpoint("alias-a", { contextLength: 4096, judgeCertified: false });
    const detailB = studioEndpoint("alias-b", { contextLength: 128000, judgeCertified: false });
    const detailC = studioEndpoint("alias-c", { contextLength: 64000, judgeCertified: false });
    const detailB2 = studioEndpoint("alias-b", { contextLength: 32768, judgeCertified: false });
    const liveBCertified = studioEndpoint("alias-b", { contextLength: 32768, judgeCertified: true });

    const { result, rerender } = renderHook(
      /** Observe partial round-trip across lagging feed transitions. */
      ({ rows, aliases }) => useStudioAliasHandoff(rows, aliases, "owner:scope"),
      { initialProps: { rows: [liveA], aliases: ["alias-a"] } },
    );

    act(/** Save 1: A -> B. */ () => {
      result.current.remember(detailB, liveA.models[0]);
      rerender({ rows: [liveA], aliases: ["alias-b"] });
    });
    act(/** Save 2: B -> C. */ () => {
      result.current.remember(detailC, detailB.models[0]);
      rerender({ rows: [liveA], aliases: ["alias-c"] });
    });
    act(/** Save 3: C -> B while feed is still on A. */ () => {
      result.current.remember(detailB2, detailC.models[0]);
      rerender({ rows: [liveA], aliases: ["alias-b"] });
    });
    expect(result.current.endpoints[0].models[0]).toEqual(detailB2.models[0]);

    // Delayed C publication still bridges to confirmed B2.
    rerender({ rows: [detailC], aliases: ["alias-b"] });
    expect(result.current.endpoints[0].models[0]).toEqual(detailB2.models[0]);

    // Live B publication retires the handoff and surfaces judgeCertified: true.
    rerender({ rows: [liveBCertified], aliases: ["alias-b"] });
    expect(result.current.endpoints[0].models[0]).toEqual(liveBCertified.models[0]);
    expect(result.current.endpoints[0].models[0].judgeCertified).toBe(true);
  });

  it("retains confirmed C settings when an A -> B -> C save sequence receives the intermediate B publication", /** Item 2: intermediate B must not drop C's confirmed load facts until C or an unrelated alias arrives. */ () => {
    const liveA = studioEndpoint("alias-a", { contextLength: 4096, judgeCertified: true });
    const detailB = studioEndpoint("alias-b", { contextLength: 128000, judgeCertified: false });
    const detailC = studioEndpoint("alias-c", { contextLength: 64000, judgeCertified: false });
    const liveC = studioEndpoint("alias-c", { contextLength: 64000, judgeCertified: true });

    const { result, rerender } = renderHook(
      /** Observe handoff across A -> B -> C as the feed steps A -> B -> C. */
      ({ rows, aliases }) => useStudioAliasHandoff(rows, aliases, "owner:scope"),
      { initialProps: { rows: [liveA], aliases: ["alias-a"] } },
    );

    act(/** Save 1 moves A -> B while feed is at A. */ () => {
      result.current.remember(detailB, liveA.models[0]);
    });
    rerender({ rows: [liveA], aliases: ["alias-b"] });

    act(/** Save 2 moves B -> C while feed is still at A. */ () => {
      result.current.remember(detailC, detailB.models[0]);
    });
    rerender({ rows: [liveA], aliases: ["alias-c"] });
    expect(result.current.endpoints[0].models[0]).toEqual(detailC.models[0]);

    // Feed advances to intermediate B: C's confirmed 64000 context must remain active, not revert to B's 128000.
    rerender({ rows: [detailB], aliases: ["alias-c"] });
    expect(result.current.endpoints[0].models[0]).toEqual(detailC.models[0]);
    expect(result.current.endpoints[0].models[0].contextLength).toBe(64000);
    expect(result.current.reconcile([detailB])[0].models[0]).toEqual(detailC.models[0]);

    // Feed catches up to C: handoff retires and live C certification flows through.
    rerender({ rows: [liveC], aliases: ["alias-c"] });
    expect(result.current.endpoints[0].models[0]).toEqual(liveC.models[0]);
    expect(result.current.endpoints[0].models[0].judgeCertified).toBe(true);
  });

  it("preserves independent model handoffs across endpoints and retires each independently", /** Recording or retiring one (endpointId, modelId) entry must keep other models' handoffs intact. */ () => {
    const ep1Id = "1a2b3c4d-0000-4000-8000-000000000001";
    const ep2Id = "1a2b3c4d-0000-4000-8000-000000000002";
    const ep1LiveA = studioEndpoint("ep1-a", { endpointId: ep1Id, modelId: "muse", contextLength: 4096 });
    const ep1DetailB = studioEndpoint("ep1-b", { endpointId: ep1Id, modelId: "muse", contextLength: 128000 });
    const ep1LiveB = studioEndpoint("ep1-b", { endpointId: ep1Id, modelId: "muse", contextLength: 128000, judgeCertified: true });
    const ep2LiveX = studioEndpoint("ep2-x", { endpointId: ep2Id, modelId: "qwen", contextLength: 8192 });
    const ep2DetailY = studioEndpoint("ep2-y", { endpointId: ep2Id, modelId: "qwen", contextLength: 64000 });

    let state = emptyStudioAliasHandoffState("owner:scope");
    state = recordStudioAliasHandoff(state, ep1DetailB, ep1LiveA.models[0]);
    state = recordStudioAliasHandoff(state, ep2DetailY, ep2LiveX.models[0]);
    expect(state.entries).toHaveLength(2);

    const bothReconciled = reconcileStudioAliasHandoff(state, [ep1LiveA, ep2LiveX]);
    expect(bothReconciled[0].models[0]).toEqual(ep1DetailB.models[0]);
    expect(bothReconciled[1].models[0]).toEqual(ep2DetailY.models[0]);

    // Advancing only ep-1 to B retires ep-1's handoff while ep-2's handoff remains active.
    const afterEp1CaughtUp = observeStudioAliasHandoff(state, [ep1LiveB, ep2LiveX], ["ep1-b", "ep2-y"], "owner:scope");
    expect(afterEp1CaughtUp.entries).toHaveLength(1);
    expect(afterEp1CaughtUp.entries[0]?.endpointId).toBe(ep2Id);

    const partialReconciled = reconcileStudioAliasHandoff(afterEp1CaughtUp, [ep1LiveB, ep2LiveX]);
    expect(partialReconciled[0].models[0]).toEqual(ep1LiveB.models[0]);
    expect(partialReconciled[1].models[0]).toEqual(ep2DetailY.models[0]);
  });
});
