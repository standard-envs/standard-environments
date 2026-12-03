import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { endpointFromWire, endpointWireSchema } from "@/data/client";
import { useStudioAliasHandoff } from "./use-studio-alias-handoff";
import { useStudioModelBindings } from "./use-studio-model-bindings";

/** One owned Studio model with the facts returned by the endpoint API. */
function endpoint(alias: string, revokedAt: string | null = null) {
  return endpointFromWire(endpointWireSchema.parse({
    endpoint_id: "1a2b3c4d-0000-4000-8000-000000000001", label: "Studio", access: "relay",
    server_kind: "unsloth_studio", created_at: "2026-09-02T10:00:00Z", revoked_at: revokedAt,
    public_url: null, relay_port: null, has_upstream_key: false, anthropic_dialect: true,
    last_probe_at: null, last_seen_at: null, status: "connected",
    models: [{
      model_id: "muse", display_name: "MUSE", gateway_alias: alias, harbor_model_name: `openai/${alias}`,
      supports_tools: true, supports_vision: false, supports_reasoning: null, loaded: true,
      context_length: 4096, quantization: "Q4_K_M", judge_certified: alias === "old",
      judge_certified_at: null, judge_certification_reason: null,
      seen_at: "2026-09-02T10:00:00Z", disappeared_at: null, parallel_slots: 1,
      load_options: {native_context_length: 128000, context_length: 4096, parallel_slots: 1,
        gguf_variant: "Q4_K_M", speculative_decoding: null, server_build: null},
    }],
  }));
}

describe("useStudioModelBindings", () => {
  it("keeps the selected alias on its stable model while taking current endpoint facts", () => {
    const { result, rerender } = renderHook(({ row }) => useStudioModelBindings([row], ["old"], "owner"), {
      initialProps: {row: endpoint("old")},
    });
    rerender({row: endpoint("new")});
    expect(result.current.get("old")).toMatchObject({
      endpointId: endpoint("old").id, model: {modelId: "muse", gatewayAlias: "old", judgeCertified: false},
    });
  });

  it.each(["revoked", "removed", "owner changed", "selection changed"])("drops the binding when %s", (change) => {
    const old = endpoint("old");
    const {result, rerender} = renderHook(({rows, aliases, owner}) => useStudioModelBindings(rows, aliases, owner), {
      initialProps: {rows: [old], aliases: ["old"], owner: "first"},
    });
    rerender({
      rows: change === "removed" ? [] : [endpoint("new", change === "revoked" ? "2026-09-02T11:00:00Z" : null)],
      aliases: change === "selection changed" ? [] : ["old"],
      owner: change === "owner changed" ? "second" : "first",
    });
    expect(result.current.has("old")).toBe(false);
    rerender({rows: [endpoint("new")], aliases: ["old"], owner: "first"});
    expect(result.current.has("old")).toBe(false);
  });
});


describe("useStudioAliasHandoff", () => {
  it("keeps authorized model facts across the old-to-new selection handoff", () => {
    const old = endpoint("old");
    const fresh = endpoint("new");
    const {result, rerender} = renderHook(({aliases}) => useStudioAliasHandoff([old], aliases, "owner"), {
      initialProps: {aliases: ["old"]},
    });
    act(() => { result.current.remember(fresh, old.models[0]); });
    rerender({aliases: ["new"]});
    expect(result.current.endpoints[0].models[0]).toEqual(fresh.models[0]);
    expect(result.current.endpoints[0].models[0].judgeCertified).toBe(false);
  });

  it("keeps the original feed alias across two replacement saves", () => {
    const old = endpoint("old");
    const replacement = endpoint("new");
    const latest = endpoint("third");
    const {result, rerender} = renderHook(({aliases}) => useStudioAliasHandoff([old], aliases, "owner"), {
      initialProps: {aliases: ["old"]},
    });
    act(() => { result.current.remember(replacement, old.models[0]); });
    rerender({aliases: ["new"]});
    act(() => {
      result.current.remember(latest, replacement.models[0]);
      rerender({aliases: ["third"]});
    });
    expect(result.current.endpoints[0].models[0]).toEqual(latest.models[0]);
    expect(result.current.reconcile([old])[0].models[0]).toEqual(latest.models[0]);
  });

  it("updates pending replacement facts after a same-alias save", () => {
    const old = endpoint("old");
    const replacementRow = endpoint("new");
    const replacement = {...replacementRow, models: [{...replacementRow.models[0], judgeCertified: true}]};
    const refreshedRow = endpoint("new");
    const refreshed = {...refreshedRow, models: [{...refreshedRow.models[0], contextLength: 128000,
      loadOptions: {...refreshedRow.models[0].loadOptions!, contextLength: 128000}}]};
    const {result, rerender} = renderHook(({aliases}) => useStudioAliasHandoff([old], aliases, "owner"), {
      initialProps: {aliases: ["old"]},
    });
    act(() => { result.current.remember(replacement, old.models[0]); });
    rerender({aliases: ["new"]});
    act(() => { result.current.remember(refreshed, replacement.models[0]); });
    expect(result.current.endpoints[0].models[0]).toEqual(refreshed.models[0]);
    expect(result.current.endpoints[0].models[0].judgeCertified).toBe(false);
  });

  it("does not retain same-alias facts without an alias handoff", () => {
    const live = endpoint("new");
    const refreshed = {...live, models: [{...live.models[0], contextLength: 128000,
      loadOptions: {...live.models[0].loadOptions!, contextLength: 128000}}]};
    const {result} = renderHook(() => useStudioAliasHandoff([live], ["new"], "owner"));
    act(() => { result.current.remember(refreshed, live.models[0]); });
    expect(result.current.endpoints[0].models[0]).toEqual(live.models[0]);
  });

  it.each(["caught up", "advanced", "model removed", "endpoint removed", "revoked", "owner changed", "selection changed"])(
    "retires detail facts when the feed or selection is %s", (change) => {
      const old = endpoint("old");
      const fresh = endpoint("new");
      const {result, rerender} = renderHook(({rows, aliases, scope}) => useStudioAliasHandoff(rows, aliases, scope), {
        initialProps: {rows: [old], aliases: ["old"], scope: "first"},
      });
      act(() => { result.current.remember(fresh, old.models[0]); });
      rerender({rows: [old], aliases: ["new"], scope: "first"});
      expect(result.current.endpoints[0].models[0].gatewayAlias).toBe("new");
      const row = change === "revoked" ? endpoint("old", "2026-09-02T11:00:00Z")
        : change === "caught up" ? endpoint("new") : change === "advanced" ? endpoint("third") : old;
      const rows = change === "endpoint removed" ? [] : change === "model removed" ? [{...row, models: []}] : [row];
      if (change !== "selection changed" && change !== "owner changed") {
        expect(result.current.reconcile(rows)).toEqual(rows);
      }
      rerender({rows, aliases: change === "selection changed" ? [] : ["new"], scope: change === "owner changed" ? "second" : "first"});
      expect(result.current.endpoints).toEqual(rows);
      rerender({rows: [old], aliases: ["new"], scope: "first"});
      expect(result.current.endpoints[0].models[0].gatewayAlias).toBe("old");
    },
  );
});
