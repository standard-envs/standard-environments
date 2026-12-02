import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { ZERO_PENDING } from "@/lib/zero-connection";

import * as api from "./client";
import { useVault } from "./hooks";

const zero = vi.hoisted(() => ({
  credentials: vi.fn(),
  options: vi.fn(),
}));

vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/zero-reads")>(),
  useZeroVaultCredentials: zero.credentials,
  useZeroVaultOptions: zero.options,
}));

afterEach(() => vi.unstubAllGlobals());

it("loads the ready Vault from Zero without credential, options, or usage GETs", async () => {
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
  const vault = renderHook(() => useVault("dev-contributor", {
    credentialOptions: true,
    credentialUsage: true,
    agentRoster: true,
  }), { wrapper: Wrapper });

  try {
    await waitFor(() => expect(vault.result.current.resources.endpoints).toEqual([]));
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

it("uses the owner's current Zero fields and drops a replaced usage answer", () => {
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
  const vault = renderHook(() => useVault("dev-contributor", { credentialUsage: true }), { wrapper: Wrapper });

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

it("holds Vault GETs while Zero is pending and reads REST once when it cannot answer", async () => {
  installFakeEventSource();
  zero.credentials.mockReturnValue(ZERO_PENDING);
  zero.options.mockReturnValue(ZERO_PENDING);
  const credential = vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
  const options = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(() => useVault("dev-contributor", {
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
    await waitFor(() => expect(vault.result.current.resources.credentials).toEqual([]));
    expect(vault.result.current.isLoading).toBe(false);
    expect(credential).toHaveBeenCalledOnce();
    expect(usage).toHaveBeenCalledOnce();
    expect(options).toHaveBeenCalledOnce();
  } finally {
    vault.unmount();
    client.clear();
  }
});
