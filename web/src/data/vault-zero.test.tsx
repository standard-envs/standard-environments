import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { CredentialOption } from "@/contracts";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { ZERO_PENDING } from "@/lib/zero-connection";

import * as api from "./client";
import { useVault } from "./hooks";

const zero = vi.hoisted(/** Share the mocked replica feeds across hook mounts. */ () => ({
  credentials: vi.fn(),
  options: vi.fn(),
}));

vi.mock("@/lib/zero-reads", /** Keep other Zero hooks real while controlling the Vault feeds. */ async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/zero-reads")>(),
  useZeroVaultCredentials: zero.credentials,
  useZeroVaultOptions: zero.options,
}));

afterEach(/** Restore the per-test browser transport. */ () => vi.unstubAllGlobals());

it("loads the ready Vault from Zero without credential, options, or usage GETs", /** Ready replica feeds avoid their REST reads. */ async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue([]);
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
    expect(endpoints).toHaveBeenCalledOnce();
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
