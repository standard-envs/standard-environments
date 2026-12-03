import { QueryClient } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { CredentialOption, ModelEndpoint } from "@/contracts";
import { installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";
import { ZERO_PENDING } from "@/lib/zero-connection";

import * as api from "./client";
import { queryKeys, useVault } from "./hooks";

const zero = vi.hoisted(/** Share the mocked replica feeds across hook mounts. */ () => ({
  credentials: vi.fn(),
  endpoints: vi.fn(),
  options: vi.fn(),
}));

vi.mock("@/lib/zero-reads", /** Keep other Zero hooks real while controlling the Vault feeds. */ async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/zero-reads")>(),
  useZeroVaultCredentials: zero.credentials,
  useZeroVaultEndpoints: zero.endpoints,
  useZeroVaultOptions: zero.options,
}));

const ownerEndpoint = {
  endpointId: "1a2b3c4d-0000-4000-8000-000000000001", userId: "dev-contributor",
  createdAt: Date.parse("2026-12-02T00:00:00Z"), revokedAt: null, status: "connected", lastSeenAt: null,
  display: {
    label: "workstation", access: "relay", server_kind: "lmstudio", public_url: null,
    relay_port: 20000, has_upstream_key: true, anthropic_dialect: true,
    last_probe_at: null, probe_reason: null, models: [],
  },
};

beforeEach(/** Default endpoint reads to the REST fallback unless a test supplies Zero rows. */ () => zero.endpoints.mockReturnValue(undefined));

afterEach(/** Restore the per-test browser transport. */ () => vi.unstubAllGlobals());

it("loads the ready Vault from Zero without credential, options, or usage GETs", /** Ready replica feeds avoid their REST reads. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.endpoints.mockReturnValue([]);
  zero.options.mockReturnValue({
    id: "deployment",
    options: [{ provider: "openai", label: "OpenAI", kinds: ["api_key"], delivery: "env" }],
    displayFacts: {},
  });
  const credentials = vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const options = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
  const endpoints = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const roster = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Mount the public Vault data hook. */ () => useVault("dev-contributor", {
    credentialOptions: true,
    credentialUsage: true,
    agentRoster: true,
  }), { wrapper: Wrapper });

  try {
    await waitFor(/** Observe the asynchronous REST result. */ () => expect(vault.result.current.resources.endpoints).toEqual([]));
    expect(credentials).not.toHaveBeenCalled();
    expect(options).not.toHaveBeenCalled();
    expect(usage).not.toHaveBeenCalled();
    expect(endpoints).not.toHaveBeenCalled();
    expect(roster).toHaveBeenCalledOnce();
    expect(vault.result.current.resources.credentials).toEqual([]);
    expect(vault.result.current.resources.credentialUsage).toEqual([]);
    expect(vault.result.current.resources.credentialOptions).toMatchObject([{ provider: "openai" }]);
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("uses the owner's current Zero fields and drops a replaced usage answer", /** Metadata and saved allowance follow the current replica fields. */ () => {
  installFakeEventSource();
  const id = "e53f6c38-ffd8-4680-9216-465264bd5809";
  const checkedAt = "2026-12-02T00:00:00.000Z";
  const row = {
    credentialId: id,
    userId: "dev-contributor",
    provider: "openai",
    kind: "api_key",
    label: "inference",
    hint: "saved key",
    isDefault: false,
    createdAt: Date.parse(checkedAt),
    lastUsedAt: null,
    expiresAt: null,
    revokedAt: null,
    adminCredentialId: null,
    displayHealth: "valid",
    displayUnusableReason: null,
    vaultStatedBalance: { amount: "42.50", on: "2026-12-01" },
    vaultUsage: {
      credential_id: id, status: "ok", detail: "saved allowance", checked_at: checkedAt,
      windows: [], balance: null, spent: null,
    },
  };
  zero.credentials.mockReturnValue([{ ...row, userId: "someone-else" }, row]);
  zero.options.mockReturnValue({
    id: "deployment", options: [],
    displayFacts: {
      "openai:api_key": {
        credential_source: "byo_api_key", default_max_concurrency: null, lists_models: true,
        gateway_env: { OPENAI_BASE_URL: "https://example.invalid/k/{credential_name}", OPENAI_API_KEY: "<your SE key>" },
      },
    },
  });
  const credentials = vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Mount the public Vault data hook. */ () => useVault("dev-contributor", { credentialUsage: true }), { wrapper: Wrapper });

  try {
    expect(vault.result.current.resources.credentials).toMatchObject([{
      id, health: "valid", usable: true, listsModels: true,
      statedBalance: { amount: "42.50", on: "2026-12-01" },
      gatewayEnv: { OPENAI_BASE_URL: "https://example.invalid/k/inference", OPENAI_API_KEY: "<your SE key>" },
    }]);
    expect(vault.result.current.resources.credentialUsage).toMatchObject([{ credentialId: id, checkedAt }]);

    zero.credentials.mockReturnValue([{
      ...row, displayHealth: "expired", displayUnusableReason: "expired", vaultUsage: null,
    }]);
    vault.rerender();
    expect(vault.result.current.resources.credentials).toMatchObject([{
      id, health: "expired", usable: false, unusableReason: "expired",
    }]);
    expect(vault.result.current.resources.credentials?.[0]).not.toHaveProperty("gatewayEnv");
    expect(vault.result.current.resources.credentialUsage).toEqual([]);
    expect(credentials).not.toHaveBeenCalled();
    expect(usage).not.toHaveBeenCalled();
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("holds Vault GETs while Zero is pending and reads REST once when it cannot answer", /** Pending rows wait before selecting REST. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue(ZERO_PENDING);
  zero.options.mockReturnValue(ZERO_PENDING);
  const credential = vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
  const options = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Mount the public Vault data hook. */ () => useVault("dev-contributor", {
    credentialOptions: true, credentialUsage: true,
  }), { wrapper: Wrapper });

  try {
    expect(vault.result.current.isLoading).toBe(true);
    expect(credential).not.toHaveBeenCalled();
    expect(usage).not.toHaveBeenCalled();
    expect(options).not.toHaveBeenCalled();
    zero.credentials.mockReturnValue(undefined);
    zero.options.mockReturnValue(undefined);
    vault.rerender();
    await waitFor(/** Observe the asynchronous REST result. */ () => expect(vault.result.current.resources.credentials).toEqual([]));
    expect(vault.result.current.isLoading).toBe(false);
    expect(credential).toHaveBeenCalledOnce();
    expect(usage).toHaveBeenCalledOnce();
    expect(options).toHaveBeenCalledOnce();
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("waits for requested options when Zero has no credential rows", /** A ready empty credential list does not answer the options feed. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(ZERO_PENDING);
  let resolveOptions!: (options: readonly CredentialOption[]) => void;
  const options = vi.spyOn(api, "fetchCredentialOptions").mockImplementation(/** Delay the fallback response. */ () =>
    new Promise(/** Expose when the provider list finishes. */ (resolve) => {
      resolveOptions = resolve;
    }),
  );
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Read credentials and options through the public hook. */ () => useVault("dev-contributor", {
    credentialOptions: true,
  }), { wrapper: Wrapper });

  try {
    expect(vault.result.current.isLoading).toBe(true);
    expect(vault.result.current.resources.credentialOptions).toEqual([]);
    expect(options).not.toHaveBeenCalled();

    zero.options.mockReturnValue(undefined);
    vault.rerender();
    await waitFor(/** Wait until the REST options request starts. */ () => expect(options).toHaveBeenCalledOnce());
    expect(vault.result.current.isLoading).toBe(true);

    await act(/** Complete the delayed options request with the deployment's provider. */ async () => {
      resolveOptions([{ provider: "openai", label: "OpenAI", kinds: ["api_key"], delivery: "env" }]);
      await Promise.resolve();
    });
    await waitFor(/** Wait until the requested provider is visible. */ () => {
      expect(vault.result.current.resources.credentialOptions).toMatchObject([{ provider: "openai" }]);
      expect(vault.result.current.isLoading).toBe(false);
    });
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("finishes loading when an empty deployment option list is ready", /** A ready empty options list is a complete answer. */ () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(ZERO_PENDING);
  vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Read the empty Vault through its public hook. */ () => useVault("dev-contributor", {
    credentialOptions: true,
  }), { wrapper: Wrapper });

  try {
    expect(vault.result.current.isLoading).toBe(true);
    zero.options.mockReturnValue({ id: "deployment", options: [], displayFacts: {} });
    vault.rerender();
    expect(vault.result.current.isLoading).toBe(false);
    expect(vault.result.current.resources.credentialOptions).toEqual([]);
  } finally {
    vault.unmount();
    client.clear();
  }
});

it.each([
  ["future credential kind", { kind: "future_kind" }, {}, "metadata"],
  ["invalid balance", { vaultStatedBalance: { amount: 42, on: "2026-12-01" } }, {}, "metadata"],
  ["invalid timestamp", { createdAt: Number.POSITIVE_INFINITY }, {}, "metadata"],
  ["invalid optional timestamp", { expiresAt: Number.POSITIVE_INFINITY }, {}, "metadata"],
  ["future option kind", {}, { options: [{ provider: "openai", label: "OpenAI", kinds: ["future_kind"], delivery: "env" }] }, "options"],
  ["invalid usage", { vaultUsage: { status: "future_status" } }, {}, "usage"],
])("falls back to REST for %s without throwing during render", /** Exercise invalid replica data through the normal Vault entry point. */ async (_name, rowPatch, optionsPatch, fallback) => {
  installFakeEventSource();
  const fact = { credential_source: "byo_api_key", default_max_concurrency: null, lists_models: true, gateway_env: null };
  zero.credentials.mockReturnValue([{
    credentialId: "e53f6c38-ffd8-4680-9216-465264bd5809", userId: "dev-contributor",
    provider: "openai", kind: "api_key", label: "inference", hint: "saved key",
    isDefault: false, createdAt: Date.parse("2026-12-02T00:00:00.000Z"),
    lastUsedAt: null, expiresAt: null, revokedAt: null, adminCredentialId: null,
    displayHealth: "valid", displayUnusableReason: null, vaultStatedBalance: null,
    vaultUsage: null, ...rowPatch,
  }]);
  zero.options.mockReturnValue({
    id: "deployment", options: [],
    displayFacts: { "openai:api_key": fact, "openai:future_kind": fact }, ...optionsPatch,
  });
  let resolveFallback!: (answer: []) => void;
  const pendingFallback = new Promise<[]>(/** Keep the selected REST feed pending. */ (resolve) => {
    resolveFallback = resolve;
  });
  const credentials = vi.spyOn(api, "fetchCredentials").mockReturnValue(pendingFallback);
  const options = vi.spyOn(api, "fetchCredentialOptions").mockReturnValue(pendingFallback);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockReturnValue(pendingFallback);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Read every Vault replica feed. */ () => useVault("dev-contributor", {
    credentialOptions: true, credentialUsage: true,
  }), { wrapper: Wrapper });
  try {
    await waitFor(/** Wait for the affected fallback to start. */ () => {
      expect(credentials).toHaveBeenCalledTimes(fallback === "metadata" ? 1 : 0);
      expect(options).toHaveBeenCalledTimes(fallback === "options" ? 1 : 0);
      expect(usage).toHaveBeenCalledTimes(fallback === "usage" ? 1 : 0);
    });
    expect(vault.result.current.isLoading).toBe(true);
    act(/** Deliver the REST answer. */ () => resolveFallback([]));
    await waitFor(/** Check that every requested feed has settled. */ () => expect(vault.result.current.isLoading).toBe(false));
    expect(vault.result.current.error).toBeNull();
    expect(vault.result.current.credentialUsageError).toBeNull();
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("keeps REST validation failures in the Vault error state after replica fallback", /** A REST response this bundle cannot read remains a settled query error. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([{ userId: "dev-contributor", provider: "openai", kind: "future_kind", vaultUsage: {} }]);
  zero.options.mockReturnValue({ id: "deployment", displayFacts: {}, options: [] });
  const metadataError = new Error("REST credential contract changed");
  const usageError = new Error("REST usage contract changed");
  vi.spyOn(api, "fetchCredentials").mockRejectedValue(metadataError);
  vi.spyOn(api, "fetchStoredCredentialUsage").mockRejectedValue(usageError);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Mount the public hook through replica and REST failures. */ () => useVault("dev-contributor", {
    credentialUsage: true,
  }), { wrapper: Wrapper });
  try {
    await waitFor(/** Observe both settled fallback errors. */ () => {
      expect(vault.result.current.error).toBe(metadataError);
      expect(vault.result.current.credentialUsageError).toBe(usageError);
      expect(vault.result.current.isLoading).toBe(false);
    });
  } finally {
    vault.unmount();
    client.clear();
  }
});


it("reads owner live endpoints and applies probe, relay lapse and revoke updates without endpoint GETs", /** Exercise the public Vault hook with an authoritative endpoint feed. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  const model = {
    model_id: "qwen/local", display_name: "Qwen", gateway_alias: "sh-qwen", harbor_model_name: "openai/sh-qwen",
    supports_tools: true, supports_vision: false, supports_reasoning: true, context_length: 8192, loaded: true,
    judge_certified: false, judge_certified_at: null, judge_certification_reason: "not certified",
    seen_at: "2026-12-02T00:00:00Z", disappeared_at: null, sampling: { temperature: 0.2 },
    load_options: { requested: null, native_context_length: 32768, context_length: 8192,
      parallel_slots: 2, gguf_variant: "Q4", speculative_decoding: false, server_build: "build-1",
      settings: { cache_type_kv: "q8_0" } },
  };
  const row = {
    ...ownerEndpoint,
    display: { ...ownerEndpoint.display,
      models: [model, { ...model, model_id: "gone", disappeared_at: "2026-12-01T00:00:00Z" }],
      endpoint_id: "stale-id", status: "disconnected", last_seen_at: "stale", revoked_at: "stale",
    },
  };
  zero.endpoints.mockReturnValue([{ ...row, userId: "former-owner" }, row]);
  const endpoints = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Mount the normal Vault entry point. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    expect(endpoints).not.toHaveBeenCalled();
    expect(streamSubjects()).not.toContain("endpoints:dev-contributor");
    expect(vault.result.current.resources.endpoints).toMatchObject([{
      id: row.endpointId, label: "workstation", status: "connected", hasUpstreamKey: true,
      createdAt: "2026-12-02T00:00:00.000Z", models: [{ modelId: "qwen/local", loaded: true,
        sampling: { temperature: 0.2 }, loadOptions: { parallelSlots: 2, settings: { cache_type_kv: "q8_0" } } }],
    }]);
    expect(vault.result.current.resources.endpoints?.[0]).not.toHaveProperty("lastSeenAt");
    zero.endpoints.mockReturnValue([{ ...row, display: { ...row.display, probe_reason: "probe failed", models: [] },
      status: "disconnected", lastSeenAt: Date.parse("2026-12-02T00:01:00Z") }]);
    vault.rerender();
    expect(vault.result.current.resources.endpoints).toMatchObject([{
      probeReason: "probe failed", status: "disconnected", lastSeenAt: "2026-12-02T00:01:00.000Z", models: [],
    }]);
    zero.endpoints.mockReturnValue([]);
    vault.rerender();
    expect(vault.result.current.resources.endpoints).toEqual([]);
    expect(endpoints).not.toHaveBeenCalled();
  } finally {
    vault.unmount();
    client.clear();
  }
});


it.each([
  ["disconnected", undefined],
  ["malformed display", [{ ...ownerEndpoint, display: {} }]],
  ["malformed nested model", [{ ...ownerEndpoint, display: { ...ownerEndpoint.display, models: [{ model_id: "bad-model" }] } }]],
  ["invalid liveness timestamp", [{ ...ownerEndpoint, lastSeenAt: Number.POSITIVE_INFINITY }]],
  ["invalid creation timestamp", [{ ...ownerEndpoint, createdAt: Number.POSITIVE_INFINITY }]],
])("uses endpoint REST and its live subject for %s", /** Invalid or unavailable replica answers restore the existing endpoint transport. */ async (_name, answer) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue(answer);
  const endpoints = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Mount the Vault through fallback. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    await waitFor(/** Read the owner REST answer. */ () => expect(vault.result.current.resources.endpoints).toEqual([]));
    expect(endpoints).toHaveBeenCalledOnce();
    expect(streamSubjects()).toContain("endpoints:dev-contributor");
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("clears the former owner's endpoints while the replacement feed is pending", /** A viewer switch cannot reuse old replica or REST rows. */ () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue([{ ...ownerEndpoint, userId: "alice" }]);
  const endpoints = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Read the currently selected owner. */ ({ userId }) => useVault(userId), {
    wrapper: Wrapper, initialProps: { userId: "alice" },
  });
  try {
    expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "workstation" }]);
    zero.endpoints.mockReturnValue(ZERO_PENDING);
    vault.rerender({ userId: "bob" });
    expect(vault.result.current.resources.endpoints).toBeUndefined();
    expect(vault.result.current.endpointsLoading).toBe(true);
    expect(endpoints).not.toHaveBeenCalled();
    zero.endpoints.mockReturnValue([{ ...ownerEndpoint, userId: "alice" }]);
    vault.rerender({ userId: "bob" });
    expect(vault.result.current.resources.endpoints).toEqual([]);
  } finally {
    vault.unmount();
    client.clear();
  }
});


it("uses the REST decoder with the projected label and authoritative liveness", /** Older display JSON cannot override the projected label or liveness. */ () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue([{ ...ownerEndpoint, label: "Renamed relay", status: "future-status",
    lastSeenAt: Date.parse("2026-12-02T00:01:00Z"),
    display: { ...ownerEndpoint.display, label: "Previous relay label", status: "connected", last_seen_at: "stale" } }]);
  const endpoints = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Read the replica through the public hook. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    expect(vault.result.current.resources.endpoints).toMatchObject([
      {label: "Renamed relay", status: "unknown", lastSeenAt: "2026-12-02T00:01:00.000Z"},
    ]);
    expect(endpoints).not.toHaveBeenCalled();
  } finally {
    vault.unmount();
    client.clear();
  }
});


it.each([false, true])("hides cached endpoints after replica authority revocation until REST reauthorizes; denied=%s", /** A revoked replica cannot expose an older REST cache while ownership is checked. */ async (denied) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue([ownerEndpoint]);
  const cached: ModelEndpoint[] = [{ id: ownerEndpoint.endpointId, label: "OLD PRIVATE ENDPOINT", access: "relay",
    hasUpstreamKey: true, anthropicDialect: true, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [] }];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } } });
  client.setQueryData(queryKeys.endpoints("dev-contributor"), cached, { updatedAt: Date.now() - 1000 });
  let resolve!: (rows: readonly ModelEndpoint[]) => void;
  let reject!: (error: Error) => void;
  const endpoints = vi.spyOn(api, "fetchEndpoints").mockImplementation(/** Delay the new owner authorization. */ () =>
    new Promise(/** Control the authorization outcome. */ (accept, refuse) => { resolve = accept; reject = refuse; }));
  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(/** Read the owner's ready replica before withdrawing it. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "workstation" }]);
    zero.endpoints.mockReturnValue({ zeroReadRevokedAt: Date.now() });
    vault.rerender();
    expect(vault.result.current.resources.endpoints).toBeUndefined();
    await waitFor(/** A fresh authorization must run even for an otherwise fresh REST cache. */ () => expect(endpoints).toHaveBeenCalledOnce());
    await act(/** Finish the authorization without permitting old data to resurface. */ async () => {
      if (denied) reject(new Error("Endpoint owner authorization denied"));
      else resolve([{ ...cached[0], label: "REAUTHORIZED ENDPOINT" }]);
    });
    await waitFor(/** Expose only the new owner-authorized answer or its error. */ () => {
      if (denied) {
        expect(vault.result.current.endpointsError?.message).toContain("authorization denied");
        expect(vault.result.current.resources.endpoints).toBeUndefined();
      } else expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "REAUTHORIZED ENDPOINT" }]);
    });
  } finally {
    vault.unmount();
    client.clear();
  }
});

it.each([false, true])("replaces a pre-withdrawal endpoint request even with cache=%s", /** A late REST answer from before the withdrawal cannot authorize access. */ async (cached) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue(undefined);
  const oldRows: ModelEndpoint[] = [{ id: ownerEndpoint.endpointId, label: "OLD PRIVATE ENDPOINT", access: "relay",
    hasUpstreamKey: true, anthropicDialect: true, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [] }];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const key = queryKeys.endpoints("dev-contributor");
  if (cached) client.setQueryData(key, oldRows);
  const requests: { signal: AbortSignal | undefined; resolve: (rows: readonly ModelEndpoint[]) => void }[] = [];
  vi.spyOn(api, "fetchEndpoints").mockImplementation(/** Leave both requests in flight until the test advances them. */ (signal) =>
    new Promise(/** Allow a cancelled transport to return a late response. */ (resolve) => requests.push({ signal, resolve })));
  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(/** Mount Vault with an active REST fallback. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    await act(/** Ensure the older request has started before withdrawing Zero authority. */ async () => {
      void client.invalidateQueries({ queryKey: key, exact: true });
    });
    expect(requests).toHaveLength(1);
    await act(/** Withdraw replica authority with the previous request unresolved. */ async () => {
      zero.endpoints.mockReturnValue({ zeroReadRevokedAt: Date.now() });
      vault.rerender();
    });
    expect(requests).toHaveLength(2);
    expect(requests[0].signal?.aborted).toBe(true);
    await act(/** Simulate the old response arriving despite cancellation. */ async () => requests[0].resolve(oldRows));
    expect(client.getQueryData(key)).toBeUndefined();
    expect(vault.result.current.resources.endpoints).toBeUndefined();
    await act(/** Let the post-withdrawal authorization finish. */ async () => requests[1].resolve([]));
    await waitFor(/** Render only the fresh authorization's empty answer. */ () => {
      expect(vault.result.current.resources.endpoints).toEqual([]);
    });
  } finally {
    vault.unmount();
    client.clear();
  }
});


it.each(["rest", "authority", "owner"] as const)("keeps Zero's removed endpoint absent through disconnect until %s settles", /** A stale REST cache cannot resurrect a removed endpoint or reset the ready page. */ async (next) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue([ownerEndpoint]);
  const oldRows: ModelEndpoint[] = [{ id: ownerEndpoint.endpointId, label: "STALE ACTIVE ENDPOINT", access: "relay",
    hasUpstreamKey: true, anthropicDialect: true, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [] }];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } } });
  const key = queryKeys.endpoints("dev-contributor");
  client.setQueryData(key, oldRows);
  const requests: { signal: AbortSignal | undefined; resolve: (rows: readonly ModelEndpoint[]) => void }[] = [];
  const endpoints = vi.spyOn(api, "fetchEndpoints").mockImplementation(/** Delay fallback so its interim answer can be inspected. */ (signal) =>
    new Promise(/** Permit even a cancelled transport to deliver its old response. */ (resolve) => requests.push({ signal, resolve })));
  const { Wrapper } = liveWrapper(client);
  const loading: boolean[] = [];
  const vault = renderHook(/** Record loading transitions while reading the verified owner's Vault. */ ({ userId }) => {
    const answer = useVault(userId);
    loading.push(answer.endpointsLoading);
    return answer;
  }, {
    wrapper: Wrapper, initialProps: { userId: "dev-contributor" },
  });
  try {
    zero.endpoints.mockReturnValue([]);
    vault.rerender({ userId: "dev-contributor" });
    expect(vault.result.current.resources.endpoints).toEqual([]);
    expect(endpoints).not.toHaveBeenCalled();
    zero.endpoints.mockReturnValue(undefined);
    vault.rerender({ userId: "dev-contributor" });
    expect(vault.result.current.resources.endpoints).toEqual([]);
    expect(vault.result.current.endpointsLoading).toBe(false);
    await waitFor(/** Disconnect requires one fresh read even if the old REST cache was fresh. */ () => expect(requests).toHaveLength(1));
    if (next === "rest") {
      await act(/** A fresh REST response replaces the held Zero answer. */ async () => requests[0].resolve([]));
      await waitFor(/** Render the completed fallback without a loading transition. */ () => expect(vault.result.current.resources.endpoints).toEqual([]));
      expect(vault.result.current.endpointsLoading).toBe(false);
      expect(loading).not.toContain(true);
    } else {
      await act(/** Explicit authority or owner changes discard the retained answer and its request. */ async () => {
        zero.endpoints.mockReturnValue(next === "authority" ? { zeroReadRevokedAt: Date.now() } : ZERO_PENDING);
        vault.rerender({ userId: next === "owner" ? "replacement-owner" : "dev-contributor" });
      });
      expect(vault.result.current.resources.endpoints).toBeUndefined();
      expect(requests[0].signal?.aborted).toBe(true);
      await act(/** A late pre-boundary response cannot restore private data. */ async () => requests[0].resolve(oldRows));
      expect(vault.result.current.resources.endpoints).toBeUndefined();
      expect(client.getQueryData(key)).toBeUndefined();
      if (next === "authority") {
        expect(requests).toHaveLength(2);
        await act(/** Finish the fresh owner authorization. */ async () => requests[1].resolve([]));
        await waitFor(/** Only the new authorized result can show. */ () => expect(vault.result.current.resources.endpoints).toEqual([]));
      } else expect(requests).toHaveLength(1);
    }
  } finally {
    vault.unmount();
    client.clear();
  }
});


it.each([false, true])("discards refused endpoint rows through later retries; REST previously succeeded=%s", /** A 403 removes both held Zero data and any newer cached REST answer. */ async (previousSuccess) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue([ownerEndpoint]);
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false, gcTime: Infinity } });
  const key = queryKeys.endpoints("dev-contributor");
  const requests: { resolve: (rows: readonly ModelEndpoint[]) => void; reject: (error: Error) => void }[] = [];
  vi.spyOn(api, "fetchEndpoints").mockImplementation(/** Hold every fallback and retry independently. */ () =>
    new Promise(/** Expose the next API outcome. */ (resolve, reject) => requests.push({ resolve, reject })));
  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(/** Read through the production query client's refusal policy. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    zero.endpoints.mockReturnValue(undefined);
    vault.rerender();
    await waitFor(/** Wait for the fresh fallback read. */ () => expect(requests).toHaveLength(1));
    if (previousSuccess) {
      await act(/** Replace Zero with a newly authorized REST answer. */ async () => requests[0].resolve([{
        id: ownerEndpoint.endpointId, label: "FRESH REST ENDPOINT", access: "relay", hasUpstreamKey: true,
        anthropicDialect: true, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [],
      }]));
      await waitFor(/** Observe the authorized REST result. */ () => expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "FRESH REST ENDPOINT" }]));
      act(/** Start a later read whose authorization can be refused. */ () => { void client.refetchQueries({ queryKey: key, exact: true }); });
      await waitFor(/** Wait for the later read. */ () => expect(requests).toHaveLength(2));
    }
    await act(/** The API's typed 403 withdraws endpoint access. */ async () => requests.at(-1)!.reject(new api.ApiRequestError("Endpoint access forbidden", 403)));
    await waitFor(/** Neither source remains visible after refusal. */ () => {
      expect(vault.result.current.endpointsError?.message).toContain("forbidden");
      expect(vault.result.current.resources.endpoints).toBeUndefined();
    });
    expect(client.getQueryData(key)).toBeUndefined();
    const count = requests.length;
    act(/** Start a retry after the authorization refusal. */ () => { void client.refetchQueries({ queryKey: key, exact: true }); });
    await waitFor(/** Wait until retry is in flight. */ () => expect(requests).toHaveLength(count + 1));
    expect(vault.result.current.resources.endpoints).toBeUndefined();
    await act(/** A transient failure cannot restore discarded private rows. */ async () => requests.at(-1)!.reject(new Error("Network unavailable")));
    await waitFor(/** A later non-authorization error keeps the rows discarded. */ () => expect(vault.result.current.endpointsError?.message).toContain("Network unavailable"));
    expect(vault.result.current.resources.endpoints).toBeUndefined();
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("keeps reauthorized Zero endpoints through pending despite an older REST refusal", /** Only the current endpoint source can withdraw the held answer. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  const forbidden = new api.ApiRequestError("Endpoint access forbidden", 403);
  const read = vi.spyOn(api, "fetchEndpoints").mockRejectedValue(forbidden);
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false, gcTime: Infinity } });
  const key = queryKeys.endpoints("dev-contributor");
  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(/** Read REST's refusal before a later Zero answer authorizes this owner. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    await waitFor(/** Settle the active REST authorization refusal. */ () => expect(vault.result.current.endpointsError).toBe(forbidden));
    expect(vault.result.current.resources.endpoints).toBeUndefined();
    zero.endpoints.mockReturnValue([ownerEndpoint]);
    vault.rerender();
    expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "workstation" }]);
    expect(client.getQueryState(key)?.error).toBe(forbidden);

    zero.endpoints.mockReturnValue(ZERO_PENDING);
    vault.rerender();

    expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "workstation" }]);
    expect(vault.result.current.endpointsLoading).toBe(false);
    expect(vault.result.current.endpointsError).toBeNull();
    expect(read).toHaveBeenCalledOnce();
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("keeps newer Zero endpoints when an older live REST request is refused", /** Disabling REST leaves its request alive without authority over the newer Zero answer. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  const request = Promise.withResolvers<readonly ModelEndpoint[]>();
  let requestSignal: AbortSignal | undefined;
  const read = vi.spyOn(api, "fetchEndpoints").mockImplementation(/** Keep the fallback request alive across Zero's source changes. */ (signal) => {
    requestSignal = signal;
    return request.promise;
  });
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false, gcTime: Infinity } });
  const key = queryKeys.endpoints("dev-contributor");
  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(/** Start the selected REST request before Zero authorizes this owner. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    await waitFor(/** Wait for the fallback request to receive TanStack's cancellation signal. */ () => expect(requestSignal).toBeDefined());
    zero.endpoints.mockReturnValue([ownerEndpoint]);
    vault.rerender();
    expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "workstation" }]);
    zero.endpoints.mockReturnValue(ZERO_PENDING);
    vault.rerender();
    expect(requestSignal?.aborted).toBe(false);
    const forbidden = new api.ApiRequestError("Endpoint access forbidden", 403);
    await act(/** Let the older request refuse access after the new Zero answer becomes held. */ async () => request.reject(forbidden));
    await waitFor(/** Confirm the still-live query's refusal reached its cache. */ () => expect(client.getQueryState(key)?.error).toBe(forbidden));

    expect(requestSignal?.aborted).toBe(false);
    expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "workstation" }]);
    expect(vault.result.current.endpointsLoading).toBe(false);
    expect(vault.result.current.endpointsError).toBeNull();
    expect(read).toHaveBeenCalledOnce();
  } finally {
    vault.unmount();
    client.clear();
  }
});

it.each([false, true])("applies a late REST refusal to every observer unless Zero answered after the request began; answered=%s", /** Only a newer complete Zero answer outranks the refused request. */ async (answered) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  const saved: ModelEndpoint = {
    id: ownerEndpoint.endpointId, label: "REST-owned relay", access: "relay", hasUpstreamKey: false,
    anthropicDialect: false, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [],
  };
  const request = Promise.withResolvers<readonly ModelEndpoint[]>();
  let requestSignal: AbortSignal | undefined;
  const historySignals: AbortSignal[] = [];
  const read = vi.spyOn(api, "fetchEndpoints").mockResolvedValueOnce([saved])
    .mockImplementation(/** Keep the second owner check and the explicit history reads in flight. */ (signal, includeRevoked) => {
      if (includeRevoked) {
        historySignals.push(signal!);
        return new Promise(/** The history transport never answers. */ () => {});
      }
      requestSignal = signal;
      return request.promise;
    });
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false, gcTime: Infinity } });
  const key = queryKeys.endpoints("dev-contributor");
  const { Wrapper } = liveWrapper(client);
  // The benchmark launcher holds two Vault observers of one shared endpoint query.
  const vault = renderHook(/** Hold the first authorized REST answer through a later owner check. */ () => [useVault("dev-contributor"), useVault("dev-contributor")], { wrapper: Wrapper });
  /** Each observer's visible endpoint rows. */
  const rows = () => vault.result.current.map(/** Read one observer. */ (observer) => observer.resources.endpoints);
  try {
    await waitFor(/** Wait for the initial authorized REST rows. */ () => expect(rows()).toEqual([[saved], [saved]]));
    act(/** Open revoked history under the same authority. */ () => { vault.result.current.forEach(/** Start one history read per observer. */ (observer) => void observer.actions["endpoints.listRevoked"]?.()); });
    act(/** Start the next owner check before Zero becomes pending. */ () => { void client.refetchQueries({queryKey: key, exact: true}); });
    await waitFor(/** Observe the second request's live cancellation signal. */ () => expect(requestSignal).toBeDefined());
    if (answered) {
      zero.endpoints.mockReturnValue([ownerEndpoint]);
      vault.rerender();
    }
    const held = rows();
    expect(held[1]).toMatchObject([{ label: answered ? "workstation" : "REST-owned relay" }]);
    zero.endpoints.mockReturnValue(ZERO_PENDING);
    vault.rerender();
    expect(requestSignal?.aborted).toBe(false);
    expect(rows()).toEqual(held);
    expect(historySignals.map(/** Read cancellation. */ (signal) => signal.aborted)).toEqual([false, false]);
    const forbidden = new api.ApiRequestError("Endpoint access forbidden", 403);
    await act(/** Refuse the same authority without a newer Zero answer. */ async () => request.reject(forbidden));
    await waitFor(/** Confirm the refused request cleared its shared cache. */ () => expect(client.getQueryState(key)?.error).toBe(forbidden));

    expect(requestSignal?.aborted).toBe(false);
    expect(client.getQueryData(key)).toBeUndefined();
    expect(rows()).toEqual(answered ? held : [undefined, undefined]);
    expect(historySignals.map(/** Read cancellation. */ (signal) => signal.aborted)).toEqual([!answered, !answered]);
    expect(read).toHaveBeenCalledTimes(4);
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("keeps a list read that succeeded after a refused history read began", /** History is optional: its late failure never withdraws the list. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  const saved: ModelEndpoint = {
    id: ownerEndpoint.endpointId, label: "REST-owned relay", access: "relay", hasUpstreamKey: false,
    anthropicDialect: false, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [],
  };
  const renamed = { ...saved, label: "Renamed relay" };
  const history = Promise.withResolvers<readonly ModelEndpoint[]>();
  let lists = 0;
  vi.spyOn(api, "fetchEndpoints").mockImplementation(/** Answer each list read and hold the history read. */ (_signal, includeRevoked) =>
    includeRevoked ? history.promise : Promise.resolve([++lists === 1 ? saved : renamed]));
  const client = createQueryClient();
  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(/** One viewer's Vault. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    await waitFor(/** Wait for the initial authorized rows. */ () => expect(vault.result.current.resources.endpoints).toEqual([saved]));
    let failure: Promise<unknown> | undefined;
    act(/** Open revoked history. */ () => { failure = vault.result.current.actions["endpoints.listRevoked"]!().catch(/** Keep the refusal. */ (error: unknown) => error); });
    await act(/** A newer list read lands first. */ async () => client.refetchQueries({queryKey: queryKeys.endpoints("dev-contributor"), exact: true}));
    await waitFor(/** Show the newer rows. */ () => expect(vault.result.current.resources.endpoints).toEqual([renamed]));
    const forbidden = new api.ApiRequestError("Endpoint access forbidden", 403);
    await act(/** Fail the older history read. */ async () => { history.reject(forbidden); expect(await failure).toBe(forbidden); });

    // The cache changes before React is told, so it shows a withdrawal without waiting.
    expect(client.getQueryData(queryKeys.endpoints("dev-contributor"))).toEqual([renamed]);
    expect(client.getQueryState(queryKeys.endpoints("dev-contributor"))?.error).toBeNull();
    expect(vault.result.current.resources.endpoints).toEqual([renamed]);
  } finally {
    vault.unmount();
    client.clear();
  }
});

it.each([false, true])("follows a REST success that lands while Zero is pending unless Zero answered after it began; answered=%s", /** The held REST list is replaced by a newer REST list. */ async (answered) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  const saved: ModelEndpoint = {
    id: ownerEndpoint.endpointId, label: "REST-owned relay", access: "relay", hasUpstreamKey: false,
    anthropicDialect: false, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [],
  };
  const request = Promise.withResolvers<readonly ModelEndpoint[]>();
  vi.spyOn(api, "fetchEndpoints").mockResolvedValueOnce([saved]).mockReturnValue(request.promise);
  const client = createQueryClient();
  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(/** One viewer's Vault. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    await waitFor(/** Wait for the initial authorized rows. */ () => expect(vault.result.current.resources.endpoints).toEqual([saved]));
    act(/** Start the next list read. */ () => { void client.refetchQueries({queryKey: queryKeys.endpoints("dev-contributor"), exact: true}); });
    if (answered) {
      zero.endpoints.mockReturnValue([ownerEndpoint]);
      vault.rerender();
    }
    const held = vault.result.current.resources.endpoints;
    zero.endpoints.mockReturnValue(ZERO_PENDING);
    vault.rerender();
    await act(/** The server no longer lists the endpoint. */ async () => request.resolve([]));
    await waitFor(/** Settle the shared query. */ () => expect(client.isFetching()).toBe(0));

    await waitFor(/** Apply or keep. */ () => expect(vault.result.current.resources.endpoints).toEqual(answered ? held : []));
  } finally {
    vault.unmount();
    client.clear();
  }
});

it.each([false, true])("keeps the latest authorized answer on a network failure; REST previously succeeded=%s", /** A transient failure preserves Zero before REST succeeds and the latest REST answer afterwards. */ async (previousSuccess) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue([ownerEndpoint]);
  const read = vi.spyOn(api, "fetchEndpoints").mockRejectedValue(new Error("Network unavailable"));
  if (previousSuccess) read.mockResolvedValueOnce([{
    id: ownerEndpoint.endpointId, label: "FRESH REST ENDPOINT", access: "relay", hasUpstreamKey: true,
    anthropicDialect: true, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [],
  }]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Read a ready replica before its transport disconnects. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    zero.endpoints.mockReturnValue(undefined);
    vault.rerender();
    if (previousSuccess) {
      await waitFor(/** Observe the newly authorized REST answer. */ () => expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "FRESH REST ENDPOINT" }]));
      await act(/** A later re-read encounters a transient network failure. */ async () => client.refetchQueries({ queryKey: queryKeys.endpoints("dev-contributor"), exact: true }));
    }
    await waitFor(/** Settle the ordinary network failure. */ () => expect(vault.result.current.endpointsError?.message).toContain("Network unavailable"));
    expect(read).toHaveBeenCalledTimes(previousSuccess ? 2 : 1);
    expect(vault.result.current.resources.endpoints).toMatchObject([{ label: previousSuccess ? "FRESH REST ENDPOINT" : "workstation" }]);
    expect(vault.result.current.endpointsLoading).toBe(false);
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("keeps a successful owner REST endpoint list visible while Zero reconnects", /** A reconnect stub must not unmount the one-time endpoint setup form. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue(undefined);
  const saved: ModelEndpoint = {
    id: ownerEndpoint.endpointId, label: "REST-owned relay", access: "relay",
    hasUpstreamKey: false, anthropicDialect: false, status: "pending",
    createdAt: "2026-12-02T00:00:00Z", models: [],
  };
  const read = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([saved]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Read the Vault data that keeps the setup form mounted. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    await waitFor(/** Wait until the successful REST fallback is visible. */ () => expect(vault.result.current.resources.endpoints).toEqual([saved]));
    expect(read).toHaveBeenCalledOnce();
    expect(vault.result.current.endpointsLoading).toBe(false);

    zero.endpoints.mockReturnValue(ZERO_PENDING);
    vault.rerender();

    expect(vault.result.current.endpointsLoading).toBe(false);
    expect(vault.result.current.resources.endpoints).toEqual([saved]);
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("keeps a reauthorized REST endpoint list visible after a transient retry failure", /** A lingering Zero revocation marker does not hide the latest authorized REST answer. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue({ zeroReadRevokedAt: 42 });
  const fresh: ModelEndpoint = {
    id: ownerEndpoint.endpointId, label: "reauthorized relay", access: "relay",
    hasUpstreamKey: false, anthropicDialect: false, status: "connected",
    createdAt: "2026-12-02T00:00:00Z", models: [],
  };
  const read = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([fresh]);
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false, gcTime: Infinity } });
  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(/** Read the public Vault hook while Zero authority is withdrawn. */ () => useVault("dev-contributor"), { wrapper: Wrapper });
  try {
    await waitFor(/** Wait for REST to reauthorize the owner and supply rows. */ () => expect(vault.result.current.resources.endpoints).toEqual([fresh]));
    read.mockRejectedValue(new Error("temporary network error"));
    await act(/** Simulate a transient failure on a later endpoint read. */ async () => {
      await client.refetchQueries({ queryKey: queryKeys.endpoints("dev-contributor"), exact: true });
    });
    expect(read).toHaveBeenCalledTimes(2);
    await waitFor(/** Observe the retry error without dropping authorized rows. */ () => expect(vault.result.current.endpointsError?.message).toBe("temporary network error"));
    expect(vault.result.current.resources.endpoints).toEqual([fresh]);

    read.mockRejectedValueOnce(new api.ApiRequestError("Endpoint access forbidden", 403));
    await act(/** A later refusal withdraws the authorization that permitted retention. */ async () => {
      await client.refetchQueries({ queryKey: queryKeys.endpoints("dev-contributor"), exact: true });
    });
    await waitFor(/** Remove the prior rows as soon as the owner check is refused. */ () => {
      expect(vault.result.current.endpointsError?.message).toContain("forbidden");
      expect(vault.result.current.resources.endpoints).toBeUndefined();
    });
    expect(client.getQueryData(queryKeys.endpoints("dev-contributor"))).toBeUndefined();

    read.mockRejectedValueOnce(new Error("Network unavailable"));
    await act(/** A transport retry after refusal cannot restore the withdrawn rows. */ async () => {
      await client.refetchQueries({ queryKey: queryKeys.endpoints("dev-contributor"), exact: true });
    });
    await waitFor(/** Keep the refused endpoint answer hidden after the later failure. */ () => {
      expect(vault.result.current.endpointsError?.message).toContain("Network unavailable");
      expect(vault.result.current.resources.endpoints).toBeUndefined();
    });
    expect(read).toHaveBeenCalledTimes(4);
  } finally {
    vault.unmount();
    client.clear();
  }
});


it("reads revoked endpoint history only through the explicit Vault action", /** A ready live answer never triggers its optional history GET. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue([ownerEndpoint]);
  const active: ModelEndpoint = { id: ownerEndpoint.endpointId, label: "live", access: "relay", hasUpstreamKey: false,
    anthropicDialect: false, status: "connected", createdAt: "2026-12-02T00:00:00Z", models: [] };
  const revoked = { ...active, id: "old", label: "revoked", status: "revoked" as const, revokedAt: "2026-12-02T00:02:00Z" };
  const read = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([active, revoked]);
  const deleted: ModelEndpoint = { ...active, status: "revoked", revokedAt: "2026-12-02T00:03:00Z" };
  const revoke = vi.spyOn(api, "revokeEndpoint").mockResolvedValue(deleted);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Replay root StrictMode effects as the development app does. */ () => useVault("dev-contributor"), {
    wrapper: Wrapper, reactStrictMode: true,
  });
  try {
    expect(read).not.toHaveBeenCalled();
    let history: readonly ModelEndpoint[] | undefined;
    await act(/** The Show revoked control invokes this action. */ async () => { history = await vault.result.current.actions["endpoints.listRevoked"]?.(); });
    expect(read).toHaveBeenCalledOnce();
    expect(read).toHaveBeenCalledWith(expect.any(AbortSignal), true);
    expect(history).toEqual([revoked]);
    let result: ModelEndpoint | undefined;
    await act(/** Preserve the DELETE's result for the open history. */ async () => {
      result = await vault.result.current.actions["endpoints.revoke"]?.(active.id);
    });
    expect(revoke).toHaveBeenCalledWith(active.id);
    expect(result).toEqual(deleted);
    expect(read).toHaveBeenCalledOnce();
    expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "workstation" }]);
    expect(vault.result.current.endpointsLoading).toBe(false);
  } finally { vault.unmount(); client.clear(); }
});


it.each(["owner", "authority"] as const)("cancels an explicit history read on %s changes", /** An old optional history request cannot deliver rows after its authorization scope ends. */ async (boundary) => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue([ownerEndpoint]);
  let finish!: (rows: readonly ModelEndpoint[]) => void;
  let historySignal: AbortSignal | undefined;
  const read = vi.spyOn(api, "fetchEndpoints").mockImplementation(/** Only the explicit history request waits. */ (signal, includeRevoked) => {
    if (!includeRevoked) return Promise.resolve([]);
    historySignal = signal;
    return new Promise(/** Permit a late response despite cancellation. */ (resolve) => { finish = resolve; });
  });
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(/** Read the currently verified owner's Vault actions. */ ({ userId }) => useVault(userId), {
    wrapper: Wrapper, initialProps: { userId: "dev-contributor" },
  });
  try {
    const previousAction = vault.result.current.actions["endpoints.listRevoked"]!;
    const history = previousAction();
    const rejected = expect(history).rejects.toMatchObject({ name: "AbortError" });
    zero.endpoints.mockReturnValue(boundary === "authority" ? { zeroReadRevokedAt: Date.now() } : ZERO_PENDING);
    vault.rerender({ userId: boundary === "owner" ? "replacement-owner" : "dev-contributor" });
    expect(historySignal?.aborted).toBe(true);
    expect(vault.result.current.actions["endpoints.listRevoked"]).not.toBe(previousAction);
    await act(/** The obsolete transport completes after the boundary. */ async () => { finish([]); await rejected; });
    expect(read.mock.calls.filter(/** Count only explicit history GETs. */ (call) => call[1] === true)).toHaveLength(1);
  } finally { vault.unmount(); client.clear(); }
});
