// Imported before ./hooks on purpose, since the two modules import each other. In this order a
// load-time read of a roster export in hooks.ts fails this file (STA-487).
import { useAgentRoster, usePickerRoster } from "./agent-roster-hooks";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./client";
import { useVault } from "./hooks";

const zero = vi.hoisted(/** Make the Zero read spies before the mock below uses them. */ () => ({
  verdicts: vi.fn(), credentials: vi.fn(), endpoints: vi.fn(), options: vi.fn() }));
vi.mock("@/lib/zero-reads", /** Replace only the verdict and vault reads with the spies. */ async (original) => ({
  ...await original<typeof import("@/lib/zero-reads")>(),
  useZeroAgentVerdicts: zero.verdicts,
  useZeroVaultCredentials: zero.credentials,
  useZeroVaultEndpoints: zero.endpoints,
  useZeroVaultOptions: zero.options,
}));

/** A deferred roster row in the API's wire format. */
function wire(name: string, state: "available" | "unavailable") {
  return {
    name, state, credential_provider: null, credential_kinds: [],
    satisfying_credential_id: null, satisfying_credential_source: null,
    reason: state === "unavailable" ? "Sign-in revoked" : null,
    routing: {
      classification: "credentialless", routing_mechanism: "credentialless", accepted_providers: [],
      model_name_separator: null, credential_channel: "undetermined", source_sha256: null,
      gateway_blocker: null, gateway_smoke_proven: false, gateway_smoke_model: null,
      self_hosted_smoke_proven: false, self_hosted_smoke_model: null,
      evidence_freshness: "fresh", evidence_error: null,
    },
  };
}

afterEach(/** Restore the API spies after each case. */ () => vi.restoreAllMocks());

beforeEach(/** Install a fake event stream and empty vault reads for each case. */ () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.endpoints.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
});

// Review finding (PR #3475): each test title documents its callback, as in the Zero handler tests.
it("refreshes picked models on a platform event when verdicts come from Zero", async () => {
  zero.verdicts.mockReturnValue([{ userId: "alice", dirtyVersion: null, verdicts: [] }]);
  const models = vi.spyOn(api, "fetchAgentModels").mockResolvedValue({
    name: "codex", state: "available", credentialKinds: [],
    routing: { classification: "subscription-cli", acceptedProviders: [], credentialChannel: "undetermined", evidenceFreshness: "fresh" },
    modelCatalog: { state: "credential_derived", choices: [] },
  } as never);
  const get = vi.spyOn(api, "fetchAgentVerdicts");
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => usePickerRoster("alice", [{ harness: "codex" }]), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(models).toHaveBeenCalledTimes(1));
    act(() => { markReady(); emitChange(["platform_models"]); });
    await waitFor(() => expect(models).toHaveBeenCalledTimes(2));
    expect(get).not.toHaveBeenCalled();
  } finally { picker.unmount(); client.clear(); }
});

it("invalidates cached models on a platform event even when no card is picked", async () => {
  zero.verdicts.mockReturnValue([{ userId: "alice", dirtyVersion: null, verdicts: [] }]);
  const { Wrapper, client } = liveWrapper();
  const key = ["agents", "alice", "models", "codex", "", ""];
  client.setQueryData(key, { name: "codex" });
  const picker = renderHook(() => usePickerRoster("alice", []), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(streamSubjects()).toContain("platform_models"));
    act(() => { markReady(); emitChange(["platform_models"]); });
    expect(client.getQueryState(key)?.isInvalidated).toBe(true);
  } finally { picker.unmount(); client.clear(); }
});

it("updates picker and Vault verdicts from the viewer's replica without a roster GET", () => {
  let state: "available" | "unavailable" = "available";
  zero.verdicts.mockImplementation((_user: string, plugin: boolean) => [{
    userId: "alice", dirtyVersion: null,
    verdicts: [{ userId: "alice", context: plugin ? "plugin" : "trial", harness: "codex", position: 0,
      verdict: wire("codex", state), reprobeDue: false }],
  }]);
  const get = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice", true), { wrapper: Wrapper });
  const vault = renderHook(() => useVault("alice", { agentRoster: true }), { wrapper: Wrapper });
  try {
    expect(picker.result.current.data?.verdicts).toMatchObject([{ name: "codex", state: "available" }]);
    expect(picker.result.current).toMatchObject({ isPending: false, isLoading: false, isSuccess: true, status: "success" });
    expect(vault.result.current.resources.agentRoster).toMatchObject([{ name: "codex", state: "available" }]);
    state = "unavailable";
    picker.rerender();
    vault.rerender();
    expect(picker.result.current.data?.verdicts).toMatchObject([{ name: "codex", state: "unavailable", reason: "Sign-in revoked" }]);
    expect(vault.result.current.resources.agentRoster).toMatchObject([{ name: "codex", state: "unavailable" }]);
    expect(get).not.toHaveBeenCalled();
  } finally {
    picker.unmount();
    vault.unmount();
    client.clear();
  }
});

it("does not show an older REST verdict after replica access is withdrawn", () => {
  let withdrawn = false;
  zero.verdicts.mockImplementation(() => withdrawn ? { zeroReadRevokedAt: 42 } : [{
    userId: "alice", dirtyVersion: null,
    verdicts: [{ userId: "alice", context: "trial", harness: "codex", position: 0,
      verdict: wire("codex", "available"), reprobeDue: false }],
  }]);
  vi.spyOn(api, "fetchAgentVerdicts").mockImplementation(() => new Promise(() => {}));
  const { Wrapper, client } = liveWrapper();
  client.setQueryData(["agents", "alice"], { verdicts: [{ name: "old-private-row" }], unreadable: [] });
  client.setQueryData(["agents", "alice", "authority", 1], { verdicts: [{ name: "previous-authority" }], unreadable: [] });
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    expect(picker.result.current.data?.verdicts).toMatchObject([{ name: "codex" }]);
    withdrawn = true;
    picker.rerender();
    expect(picker.result.current.data).toBeUndefined();
  } finally {
    picker.unmount();
    client.clear();
  }
});

it("hides an older REST verdict while a Zero-to-REST handoff reauthorizes", async () => {
  zero.verdicts.mockReturnValue([{ userId: "alice", dirtyVersion: null, verdicts: [
    { userId: "alice", context: "trial", harness: "codex", position: 0, verdict: wire("codex", "available"), reprobeDue: false },
  ] }]);
  let answer!: (value: Awaited<ReturnType<typeof api.fetchAgentVerdicts>>) => void;
  vi.spyOn(api, "fetchAgentVerdicts").mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
  const { Wrapper, client } = liveWrapper();
  client.setQueryData(["agents", "alice"], { verdicts: [{ name: "old-private-row" }], unreadable: [] });
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    expect(picker.result.current.data?.verdicts).toMatchObject([{ name: "codex" }]);
    zero.verdicts.mockReturnValue(undefined);
    picker.rerender();
    expect(picker.result.current.data).toBeUndefined();
    await act(async () => { answer({ verdicts: [], unreadable: [] }); });
    await waitFor(() => expect(picker.result.current.data).toEqual({ verdicts: [], unreadable: [] }));
  } finally { picker.unmount(); client.clear(); }
});

it("invalidates a cached REST roster for events while Zero is pending", async () => {
  zero.verdicts.mockReturnValue(ZERO_PENDING);
  const get = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { Wrapper, client } = liveWrapper();
  client.setQueryData(["agents", "alice"], { verdicts: [{ name: "old" }], unreadable: [] });
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(streamSubjects()).toContain("credentials:alice"));
    act(() => { markReady(); emitChange(["credentials:alice"]); });
    expect(get).not.toHaveBeenCalled();
    zero.verdicts.mockReturnValue(undefined);
    picker.rerender();
    await waitFor(() => expect(get).toHaveBeenCalledOnce());
  } finally { picker.unmount(); client.clear(); }
});


it("asks once for all stale trial rows while the roster stays open", async () => {
  zero.verdicts.mockReturnValue([{ userId: "alice", dirtyVersion: null, verdicts: [
    { userId: "alice", context: "trial", harness: "codex", position: 0, verdict: wire("codex", "available"), reprobeDue: true },
    { userId: "alice", context: "trial", harness: "goose", position: 1, verdict: wire("goose", "unavailable"), reprobeDue: true },
  ] }]);
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockResolvedValue();
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(1);
    picker.rerender();
    expect(reprobe).toHaveBeenCalledTimes(1);
  } finally { picker.unmount(); client.clear(); }
});

it("sends one reprobe through StrictMode effect replay", async () => {
  zero.verdicts.mockReturnValue([{ userId: "alice", dirtyVersion: null, verdicts: [
    { userId: "alice", context: "trial", harness: "codex", position: 0, verdict: wire("codex", "available"), reprobeDue: true },
  ] }]);
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockResolvedValue();
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper, reactStrictMode: true });
  try {
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(1);
  } finally { picker.unmount(); client.clear(); }
});

it("still retries a failed reprobe after StrictMode effect replay", async () => {
  vi.useFakeTimers();
  zero.verdicts.mockReturnValue([{ userId: "alice", dirtyVersion: null, verdicts: [
    { userId: "alice", context: "trial", harness: "codex", position: 0, verdict: wire("codex", "available"), reprobeDue: true },
  ] }]);
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockRejectedValueOnce(new Error("offline")).mockResolvedValue();
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper, reactStrictMode: true });
  try {
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(reprobe).toHaveBeenCalledTimes(2);
  } finally { picker.unmount(); client.clear(); vi.useRealTimers(); }
});

it("reprobes new stale episodes but not the same endpoint staying stale", async () => {
  let stale = ["codex"];
  zero.verdicts.mockImplementation(() => [{ userId: "alice", dirtyVersion: null, verdicts: ["codex", "goose"].map((name, position) => ({
    userId: "alice", context: "trial", harness: name, position, verdict: wire(name, "unavailable"), reprobeDue: stale.includes(name),
  })) }]);
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockResolvedValue();
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(1);
    picker.rerender();
    expect(reprobe).toHaveBeenCalledTimes(1);
    stale = ["codex", "goose"];
    picker.rerender();
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(2);
    stale = ["goose"];
    picker.rerender();
    stale = ["codex", "goose"];
    picker.rerender();
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(3);
  } finally { picker.unmount(); client.clear(); }
});

it("reprobes a newly stale endpoint seen while a request is pending", async () => {
  let stale = ["codex"];
  zero.verdicts.mockImplementation(() => [{ userId: "alice", dirtyVersion: null, verdicts: ["codex", "goose"].map((name, position) => ({
    userId: "alice", context: "trial", harness: name, position, verdict: wire(name, "unavailable"), reprobeDue: stale.includes(name),
  })) }]);
  let finish!: () => void;
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints")
    .mockImplementationOnce(() => new Promise<void>((resolve) => { finish = resolve; })).mockResolvedValue();
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    expect(reprobe).toHaveBeenCalledTimes(1);
    stale = ["codex", "goose"];
    picker.rerender();
    expect(reprobe).toHaveBeenCalledTimes(1);
    await act(async () => { finish(); await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(2);
  } finally { picker.unmount(); client.clear(); }
});

it("drops a queued stale event that clears before the request finishes", async () => {
  let stale = ["codex"];
  zero.verdicts.mockImplementation(() => [{ userId: "alice", dirtyVersion: null, verdicts: ["codex", "goose"].map((name, position) => ({
    userId: "alice", context: "trial", harness: name, position, verdict: wire(name, "unavailable"), reprobeDue: stale.includes(name),
  })) }]);
  let finish!: () => void;
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockImplementation(() => new Promise<void>((resolve) => { finish = resolve; }));
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    stale = ["codex", "goose"];
    picker.rerender();
    stale = ["codex"];
    picker.rerender();
    await act(async () => { finish(); await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(1);
  } finally { picker.unmount(); client.clear(); }
});

it("handles a new stale event seen during the final failed attempt", async () => {
  vi.useFakeTimers();
  let stale = ["codex"];
  zero.verdicts.mockImplementation(() => [{ userId: "alice", dirtyVersion: null, verdicts: ["codex", "goose"].map((name, position) => ({
    userId: "alice", context: "trial", harness: name, position, verdict: wire(name, "unavailable"), reprobeDue: stale.includes(name),
  })) }]);
  let fail!: (error: Error) => void;
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockRejectedValueOnce(new Error("offline"))
    .mockRejectedValueOnce(new Error("offline"))
    .mockImplementationOnce(() => new Promise<void>((_resolve, reject) => { fail = reject; })).mockResolvedValue();
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(reprobe).toHaveBeenCalledTimes(3);
    stale = ["codex", "goose"];
    picker.rerender();
    await act(async () => { fail(new Error("offline")); await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(4);
  } finally { picker.unmount(); client.clear(); vi.useRealTimers(); }
});


it("waits for Zero and reads REST when the replica cannot answer", async () => {
  zero.verdicts.mockReturnValue(ZERO_PENDING);
  const get = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    expect(picker.result.current.isPending).toBe(true);
    expect(get).not.toHaveBeenCalled();
    zero.verdicts.mockReturnValue(undefined);
    picker.rerender();
    await waitFor(() => expect(get).toHaveBeenCalledOnce());
    await waitFor(() => expect(picker.result.current.data).toEqual({ verdicts: [], unreadable: [] }));
  } finally { picker.unmount(); client.clear(); }
});


it("retries failed reprobes only a few times, then tries after a later verdict change", async () => {
  vi.useFakeTimers();
  let reason = "first refusal";
  zero.verdicts.mockImplementation(() => [{ userId: "alice", dirtyVersion: null, verdicts: [
    { userId: "alice", context: "trial", harness: "codex", position: 0,
      verdict: { ...wire("codex", "unavailable"), reason }, reprobeDue: true },
  ] }]);
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints")
    .mockRejectedValueOnce(new Error("offline"))
    .mockRejectedValueOnce(new Error("offline"))
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue();
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(reprobe).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(reprobe).toHaveBeenCalledTimes(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(reprobe).toHaveBeenCalledTimes(3);
    reason = "changed refusal";
    picker.rerender();
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledTimes(4);
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(reprobe).toHaveBeenCalledTimes(4);
  } finally { picker.unmount(); client.clear(); vi.useRealTimers(); }
});

it("cancels a failed reprobe's pending retry when the roster closes", async () => {
  vi.useFakeTimers();
  zero.verdicts.mockReturnValue([{ userId: "alice", dirtyVersion: null, verdicts: [
    { userId: "alice", context: "trial", harness: "codex", position: 0,
      verdict: wire("codex", "unavailable"), reprobeDue: true },
  ] }]);
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockRejectedValue(new Error("offline"));
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    await act(async () => { await Promise.resolve(); });
    expect(reprobe).toHaveBeenCalledOnce();
    picker.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(reprobe).toHaveBeenCalledOnce();
  } finally { picker.unmount(); client.clear(); vi.useRealTimers(); }
});
