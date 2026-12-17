import { QueryClient } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Credential, CredentialOption, CredentialUsage, ModelEndpoint } from "@/contracts";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";
import { ZERO_PENDING } from "@/lib/zero-connection";

import * as api from "./client";
import { queryKeys, useAgentRoster, useVault } from "./hooks";

const zero = vi.hoisted(/** Share mocked Zero Vault and roster feeds across mounts. */ () => ({
  credentials: vi.fn(),
  endpoints: vi.fn(),
  options: vi.fn(),
  verdicts: vi.fn(),
  providerRevokedAt: vi.fn<() => number | undefined>(() => undefined),
}));

vi.mock("@/lib/zero-reads", /** Keep other Zero hooks real while controlling Vault and roster feeds. */ async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/zero-reads")>(),
  useZeroVaultCredentials: zero.credentials,
  useZeroVaultEndpoints: zero.endpoints,
  useZeroVaultOptions: zero.options,
  useZeroAgentVerdicts: zero.verdicts,
  useZeroReadRevokedAt: zero.providerRevokedAt,
}));

const CREDENTIAL_ID = "e53f6c38-ffd8-4680-9216-465264bd5809";
const ENDPOINT_ID = "1a2b3c4d-0000-4000-8000-000000000001";
const CHECKED_AT = "2026-12-02T00:00:00.000Z";

/** Build a Zero credential row matching the shape the replica delivers. */
function zeroCredentialRow(userId: string, label: string) {
  return {
    credentialId: CREDENTIAL_ID,
    userId,
    provider: "openai",
    kind: "api_key",
    label,
    hint: "saved key",
    isDefault: false,
    createdAt: Date.parse(CHECKED_AT),
    lastUsedAt: null,
    expiresAt: null,
    revokedAt: null,
    adminCredentialId: null,
    displayHealth: "valid",
    displayUnusableReason: null,
    vaultStatedBalance: null,
    vaultUsage: {
      credential_id: CREDENTIAL_ID,
      status: "ok",
      detail: `${label} usage`,
      checked_at: CHECKED_AT,
      windows: [],
      balance: null,
      spent: null,
    },
  };
}

/** Build a Zero deployment options row matching the shape the replica delivers. */
function zeroOptionsRow(label: string) {
  return {
    id: "deployment",
    options: [{ provider: "openai", label, kinds: ["api_key"], delivery: "env" }],
    displayFacts: {
      "openai:api_key": {
        credential_source: "byo_api_key",
        default_max_concurrency: null,
        lists_models: true,
        gateway_env: null,
      },
    },
  };
}

/** Build a Zero endpoint row matching the shape the replica delivers. */
function zeroEndpointRow(userId: string, label: string) {
  return {
    endpointId: ENDPOINT_ID,
    userId,
    label,
    createdAt: Date.parse(CHECKED_AT),
    revokedAt: null,
    status: "connected",
    lastSeenAt: null,
    display: {
      access: "relay",
      server_kind: "lmstudio",
      public_url: null,
      relay_port: 20000,
      has_upstream_key: true,
      anthropic_dialect: true,
      last_probe_at: null,
      probe_reason: null,
      models: [],
    },
  };
}

/** Build a REST credential metadata object for cache seeding and deferred responses. */
function restCredential(label: string): Credential {
  return {
    id: CREDENTIAL_ID,
    provider: "openai",
    kind: "api_key",
    credentialSource: "byo_api_key",
    label,
    hint: "saved key",
    health: "valid",
    usable: true,
    isDefault: false,
    listsModels: true,
    createdAt: CHECKED_AT,
  };
}

/** Build a REST credential option object for cache seeding and deferred responses. */
function restOption(label: string): CredentialOption {
  return { provider: "openai", label, kinds: ["api_key"], delivery: "env" };
}

/** Build a REST stored credential usage object for cache seeding and deferred responses. */
function restUsage(detail: string): CredentialUsage {
  return {
    credentialId: CREDENTIAL_ID,
    status: "ok",
    detail,
    checkedAt: CHECKED_AT,
    windows: [],
  };
}

/** Build a REST endpoint object for cache seeding and deferred responses. */
function restEndpoint(label: string): ModelEndpoint {
  return {
    id: ENDPOINT_ID,
    label,
    access: "relay",
    hasUpstreamKey: true,
    anthropicDialect: true,
    status: "connected",
    createdAt: CHECKED_AT,
    models: [],
  };
}

/** Build a deferred wire verdict row matching agent-verdict-zero.test.tsx. */
function wireVerdict(name: string, state: "available" | "unavailable") {
  return {
    name,
    state,
    credential_provider: null,
    credential_kinds: [],
    satisfying_credential_id: null,
    satisfying_credential_source: null,
    reason: state === "unavailable" ? "Sign-in revoked" : null,
    routing: {
      classification: "credentialless",
      routing_mechanism: "credentialless",
      accepted_providers: [],
      model_name_separator: null,
      credential_channel: "undetermined",
      source_sha256: null,
      gateway_blocker: null,
      gateway_smoke_proven: false,
      gateway_smoke_model: null,
      self_hosted_smoke_proven: false,
      self_hosted_smoke_model: null,
      evidence_freshness: "fresh",
      evidence_error: null,
    },
  };
}

/** Build a Zero agent verdicts marker matching the replica shape. */
function zeroVerdictMarker(userId: string, name: string) {
  return [{
    userId,
    dirtyVersion: null,
    verdicts: [{
      userId,
      context: "trial",
      harness: name,
      position: 0,
      verdict: wireVerdict(name, "available"),
      reprobeDue: false,
    }],
  }];
}

/** Create a deferred request queue that records AbortSignals and allows late settlement. */
function deferredQueue<T>() {
  const calls: {
    readonly signal: AbortSignal | undefined;
    readonly resolve: (value: T) => void;
    readonly reject: (error: Error) => void;
  }[] = [];
  /** Enqueue a new deferred call. */
  const enqueue = (signal?: AbortSignal) => new Promise<T>((resolve, reject) => {
    calls.push({ signal, resolve, reject });
  });
  return { calls, enqueue };
}

beforeEach(/** Reset mocked Zero feeds and install a clean EventSource before each test. */ () => {
  installFakeEventSource();
  zero.credentials.mockReset().mockReturnValue([]);
  zero.endpoints.mockReset().mockReturnValue([]);
  zero.options.mockReset().mockReturnValue(zeroOptionsRow("Zero Options"));
  zero.verdicts.mockReset().mockReturnValue(zeroVerdictMarker("alice", "codex"));
  zero.providerRevokedAt.mockReset().mockReturnValue(undefined);
});

afterEach(/** Restore global stubs and API spies after each test. */ () => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each(["owner", "admin"] as const)(
  "masks preseeded Vault HTTP data on withdrawal, aborts late pre-withdrawal responses, persists explicit HTTP refusal across remount and stale replica callbacks, and recovers on fresh REST (%s)",
  async (role) => {
    const viewerId = role === "admin" ? "admin-user" : "owner-user";
    zero.credentials.mockReturnValue(undefined);
    zero.options.mockReturnValue(undefined);
    zero.endpoints.mockReturnValue(undefined);

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } },
    });
    const oldCred = restCredential("OLD PRIVATE CRED");
    const oldOption = restOption("OLD OPTION");
    const oldUsage = restUsage("OLD USAGE");
    client.setQueryData(queryKeys.credentials(viewerId), [oldCred]);
    client.setQueryData(queryKeys.credentialOptions(viewerId), [oldOption]);
    client.setQueryData(queryKeys.credentialUsage(viewerId), [oldUsage]);

    const credQueue = deferredQueue<readonly Credential[]>();
    const optQueue = deferredQueue<readonly CredentialOption[]>();
    const usageQueue = deferredQueue<readonly CredentialUsage[]>();
    vi.spyOn(api, "fetchCredentials").mockImplementation((signal) => credQueue.enqueue(signal));
    vi.spyOn(api, "fetchCredentialOptions").mockImplementation((signal) => optQueue.enqueue(signal));
    vi.spyOn(api, "fetchStoredCredentialUsage").mockImplementation((signal) => usageQueue.enqueue(signal));
    vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);

    const { Wrapper } = liveWrapper(client);
    const mountVault = () => renderHook(
      /** Mount useVault with options and usage enabled. */ () => useVault(viewerId, {
        credentialOptions: true,
        credentialUsage: true,
      }),
      { wrapper: Wrapper },
    );

    const first = mountVault();
    try {
      // Start older unresolved REST requests before withdrawal.
      await act(async () => {
        void client.invalidateQueries({ queryKey: queryKeys.credentials(viewerId), exact: true });
        void client.invalidateQueries({ queryKey: queryKeys.credentialOptions(viewerId), exact: true });
        void client.invalidateQueries({ queryKey: queryKeys.credentialUsage(viewerId), exact: true });
      });
      expect(credQueue.calls).toHaveLength(1);
      expect(optQueue.calls).toHaveLength(1);
      expect(usageQueue.calls).toHaveLength(1);

      // Emit a real withdrawal for credentials and options.
      const revokedAt = Date.now();
      zero.credentials.mockReturnValue({ zeroReadRevokedAt: revokedAt });
      zero.options.mockReturnValue({ zeroReadRevokedAt: revokedAt });
      first.rerender();

      // Immediate masking while awaiting fresh REST.
      expect(first.result.current.resources.credentials).toBeUndefined();
      expect(first.result.current.resources.credentialOptions).toEqual([]);
      expect(first.result.current.resources.credentialUsage).toEqual([]);
      expect(first.result.current.isLoading).toBe(true);

      // Exactly one fresh post-withdrawal read per feed starts and older requests are aborted.
      await waitFor(() => {
        expect(credQueue.calls).toHaveLength(2);
        expect(optQueue.calls).toHaveLength(2);
        expect(usageQueue.calls).toHaveLength(2);
      });
      expect(credQueue.calls[0]!.signal?.aborted).toBe(true);
      expect(optQueue.calls[0]!.signal?.aborted).toBe(true);
      expect(usageQueue.calls[0]!.signal?.aborted).toBe(true);

      // Resolving the old pre-withdrawal requests late must never leak old data.
      await act(async () => {
        credQueue.calls[0]!.resolve([oldCred]);
        optQueue.calls[0]!.resolve([oldOption]);
        usageQueue.calls[0]!.resolve([oldUsage]);
      });
      expect(first.result.current.resources.credentials).toBeUndefined();
      expect(first.result.current.resources.credentialOptions).toEqual([]);
      expect(first.result.current.resources.credentialUsage).toEqual([]);

      // Deny the fresh post-withdrawal reads with explicit HTTP 403.
      const forbidden = new api.ApiRequestError("Vault access denied", 403);
      await act(async () => {
        credQueue.calls[1]!.reject(forbidden);
        optQueue.calls[1]!.reject(forbidden);
        usageQueue.calls[1]!.reject(forbidden);
      });
      await waitFor(() => {
        expect(first.result.current.error).toBe(forbidden);
        expect(first.result.current.credentialUsageError).toBe(forbidden);
      });
      expect(first.result.current.resources.credentials).toBeUndefined();
      expect(first.result.current.resources.credentialOptions).toEqual([]);
      expect(first.result.current.resources.credentialUsage).toEqual([]);

      // Unmount, trigger a cache reset, and remount with stale complete replica callbacks.
      first.unmount();
      client.removeQueries({ queryKey: queryKeys.credentials(viewerId) });
      client.removeQueries({ queryKey: queryKeys.credentialOptions(viewerId) });
      zero.credentials.mockReturnValue([zeroCredentialRow(viewerId, "STALE COMPLETE REPLICA")]);
      zero.options.mockReturnValue(zeroOptionsRow("STALE COMPLETE OPTION"));

      const remounted = mountVault();
      try {
        // Explicit HTTP refusal survives remount, cache reset, and stale complete replica results.
        expect(remounted.result.current.resources.credentials).toBeUndefined();
        expect(remounted.result.current.resources.credentialOptions).toEqual([]);
        expect(remounted.result.current.resources.credentialUsage).toEqual([]);
        expect(remounted.result.current.error).toBe(forbidden);
        expect(remounted.result.current.credentialUsageError).toBe(forbidden);

        // Fresh REST checks start while refused; a transient 503 never lifts the 403 refusal.
        await waitFor(() => {
          expect(credQueue.calls).toHaveLength(3);
          expect(optQueue.calls).toHaveLength(3);
          expect(usageQueue.calls).toHaveLength(3);
        });
        const unavailable = new api.ApiRequestError("Service unavailable", 503);
        await act(async () => {
          credQueue.calls[2]!.reject(unavailable);
          optQueue.calls[2]!.reject(unavailable);
          usageQueue.calls[2]!.reject(unavailable);
        });
        expect(remounted.result.current.resources.credentials).toBeUndefined();
        expect(remounted.result.current.resources.credentialOptions).toEqual([]);
        expect(remounted.result.current.resources.credentialUsage).toEqual([]);

        // Once replica is withdrawn/disconnected and a fresh 200 arrives, refusal lifts and authorized REST renders.
        zero.credentials.mockReturnValue(undefined);
        zero.options.mockReturnValue(undefined);
        remounted.rerender();
        await act(async () => {
          void client.refetchQueries({ queryKey: queryKeys.credentials(viewerId), exact: true });
          void client.refetchQueries({ queryKey: queryKeys.credentialOptions(viewerId), exact: true });
          void client.refetchQueries({ queryKey: queryKeys.credentialUsage(viewerId), exact: true });
        });
        await waitFor(() => {
          expect(credQueue.calls).toHaveLength(4);
          expect(optQueue.calls).toHaveLength(4);
          expect(usageQueue.calls).toHaveLength(4);
        });
        const freshCred = restCredential("REAUTHORIZED CRED");
        const freshOption = restOption("REAUTHORIZED OPTION");
        const freshUsage = restUsage("REAUTHORIZED USAGE");
        await act(async () => {
          credQueue.calls[3]!.resolve([freshCred]);
          optQueue.calls[3]!.resolve([freshOption]);
          usageQueue.calls[3]!.resolve([freshUsage]);
        });
        await waitFor(() => {
          expect(remounted.result.current.error).toBeNull();
          expect(remounted.result.current.credentialUsageError).toBeNull();
          expect(remounted.result.current.resources.credentials).toMatchObject([{ label: "REAUTHORIZED CRED" }]);
          expect(remounted.result.current.resources.credentialOptions).toMatchObject([{ label: "REAUTHORIZED OPTION" }]);
          expect(remounted.result.current.resources.credentialUsage).toMatchObject([{ detail: "REAUTHORIZED USAGE" }]);
        });
      } finally {
        remounted.unmount();
      }
    } finally {
      client.clear();
    }
  },
);

it("isolates explicit HTTP refusal by viewer id so refusing viewer A never masks viewer B", async () => {
  zero.credentials.mockReturnValue(undefined);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue(undefined);
  zero.verdicts.mockReturnValue(undefined);

  const forbidden = new api.ApiRequestError("Forbidden", 403);
  vi.spyOn(api, "fetchCredentials").mockRejectedValueOnce(forbidden).mockResolvedValue([restCredential("Bob Cred")]);
  vi.spyOn(api, "fetchCredentialOptions").mockRejectedValueOnce(forbidden).mockResolvedValue([restOption("Bob Option")]);
  vi.spyOn(api, "fetchStoredCredentialUsage").mockRejectedValueOnce(forbidden).mockResolvedValue([restUsage("Bob Usage")]);
  vi.spyOn(api, "fetchEndpoints").mockRejectedValueOnce(forbidden).mockResolvedValue([restEndpoint("Bob Endpoint")]);
  vi.spyOn(api, "fetchAgentVerdicts").mockRejectedValueOnce(forbidden).mockResolvedValue({
    verdicts: [api.agentVerdictsFromWire([wireVerdict("bob-agent", "available")]).verdicts[0]!],
    unreadable: [],
  });

  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  const { Wrapper } = liveWrapper(client);

  const alice = renderHook(
    /** Mount Alice's Vault and observe 403 refusal on every feed. */ () => useVault("alice", {
      credentialOptions: true,
      credentialUsage: true,
      agentRoster: true,
    }),
    { wrapper: Wrapper },
  );
  try {
    await waitFor(() => {
      expect(alice.result.current.error).toBe(forbidden);
      expect(alice.result.current.endpointsError).toBe(forbidden);
      expect(alice.result.current.credentialUsageError).toBe(forbidden);
    });
    alice.unmount();

    // Switch to Bob with live Zero answers: none of Bob's feeds may be masked by Alice's refusal.
    zero.credentials.mockReturnValue([zeroCredentialRow("bob", "Bob Zero Cred")]);
    zero.options.mockReturnValue(zeroOptionsRow("Bob Zero Option"));
    zero.endpoints.mockReturnValue([zeroEndpointRow("bob", "Bob Zero Endpoint")]);
    zero.verdicts.mockReturnValue(zeroVerdictMarker("bob", "bob-zero-agent"));

    const bob = renderHook(
      /** Mount Bob's Vault on the same QueryClient after Alice was refused. */ () => useVault("bob", {
        credentialOptions: true,
        credentialUsage: true,
        agentRoster: true,
      }),
      { wrapper: Wrapper },
    );
    try {
      expect(bob.result.current.error).toBeNull();
      expect(bob.result.current.endpointsError).toBeNull();
      expect(bob.result.current.credentialUsageError).toBeNull();
      expect(bob.result.current.resources.credentials).toMatchObject([{ label: "Bob Zero Cred" }]);
      expect(bob.result.current.resources.credentialOptions).toMatchObject([{ label: "Bob Zero Option" }]);
      expect(bob.result.current.resources.credentialUsage).toMatchObject([{ detail: "Bob Zero Cred usage" }]);
      expect(bob.result.current.resources.endpoints).toMatchObject([{ label: "Bob Zero Endpoint" }]);
      expect(bob.result.current.resources.agentRoster).toMatchObject([{ name: "bob-zero-agent" }]);
    } finally {
      bob.unmount();
    }
  } finally {
    client.clear();
  }
});

it("fetches fresh REST on offline remount after Zero answered for metadata, options, usage, endpoints, and roster instead of reusing earlier fresh cache", async () => {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  const now = Date.now();
  client.setQueryData(queryKeys.credentials("alice"), [restCredential("STALE CACHED CRED")], { updatedAt: now });
  client.setQueryData(queryKeys.credentialOptions("alice"), [restOption("STALE CACHED OPTION")], { updatedAt: now });
  client.setQueryData(queryKeys.credentialUsage("alice"), [restUsage("STALE CACHED USAGE")], { updatedAt: now });
  client.setQueryData(queryKeys.endpoints("alice"), [restEndpoint("STALE CACHED ENDPOINT")], { updatedAt: now });
  client.setQueryData(queryKeys.agents("alice"), {
    verdicts: api.agentVerdictsFromWire([wireVerdict("stale-agent", "available")]).verdicts,
    unreadable: [],
  }, { updatedAt: now });

  const creds = vi.spyOn(api, "fetchCredentials").mockResolvedValue([restCredential("FRESH OFFLINE CRED")]);
  const opts = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([restOption("FRESH OFFLINE OPTION")]);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([restUsage("FRESH OFFLINE USAGE")]);
  const endpoints = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([restEndpoint("FRESH OFFLINE ENDPOINT")]);
  const roster = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue(api.agentVerdictsFromWire([wireVerdict("fresh-agent", "available")]));

  // First mount sees live Zero answers, then unmounts (e.g. Credentials -> Profile).
  zero.credentials.mockReturnValue([zeroCredentialRow("alice", "Zero Cred")]);
  zero.options.mockReturnValue(zeroOptionsRow("Zero Option"));
  zero.endpoints.mockReturnValue([zeroEndpointRow("alice", "Zero Endpoint")]);
  zero.verdicts.mockReturnValue(zeroVerdictMarker("alice", "zero-agent"));

  const { Wrapper } = liveWrapper(client);
  const first = renderHook(
    /** First mount reads from live Zero. */ () => useVault("alice", {
      credentialOptions: true,
      credentialUsage: true,
      agentRoster: true,
    }),
    { wrapper: Wrapper },
  );
  expect(first.result.current.resources.credentials).toMatchObject([{ label: "Zero Cred" }]);
  first.unmount();

  // While unmounted, Zero disconnects; returning offline must fetch fresh REST, not reuse earlier fresh cache.
  zero.credentials.mockReturnValue(undefined);
  zero.options.mockReturnValue(undefined);
  zero.endpoints.mockReturnValue(undefined);
  zero.verdicts.mockReturnValue(undefined);

  const vault = renderHook(
    /** Remount useVault while Zero is offline with a fresh-in-staleTime REST cache. */ () => useVault("alice", {
      credentialOptions: true,
      credentialUsage: true,
      agentRoster: true,
    }),
    { wrapper: Wrapper },
  );
  try {
    await waitFor(() => {
      expect(creds).toHaveBeenCalledOnce();
      expect(opts).toHaveBeenCalledOnce();
      expect(usage).toHaveBeenCalledOnce();
      expect(endpoints).toHaveBeenCalledOnce();
      expect(roster).toHaveBeenCalledOnce();
    });
    await waitFor(() => {
      expect(vault.result.current.resources.credentials).toMatchObject([{ label: "FRESH OFFLINE CRED" }]);
      expect(vault.result.current.resources.credentialOptions).toMatchObject([{ label: "FRESH OFFLINE OPTION" }]);
      expect(vault.result.current.resources.credentialUsage).toMatchObject([{ detail: "FRESH OFFLINE USAGE" }]);
      expect(vault.result.current.resources.endpoints).toMatchObject([{ label: "FRESH OFFLINE ENDPOINT" }]);
      expect(vault.result.current.resources.agentRoster).toMatchObject([{ name: "fresh-agent" }]);
    });
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("keeps explicit HTTP denial on endpoints and agent roster across remount, cache reset, and stale complete replica callbacks until REST recovers", async () => {
  zero.endpoints.mockReturnValue(undefined);
  zero.verdicts.mockReturnValue(undefined);

  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  const unauthorized = new api.ApiRequestError("Unauthorized", 401);
  const epQueue = deferredQueue<readonly ModelEndpoint[]>();
  const rosterQueue = deferredQueue<Awaited<ReturnType<typeof api.fetchAgentVerdicts>>>();
  vi.spyOn(api, "fetchEndpoints").mockImplementation((signal) => epQueue.enqueue(signal));
  vi.spyOn(api, "fetchAgentVerdicts").mockImplementation((signal) => rosterQueue.enqueue(signal));

  const { Wrapper } = liveWrapper(client);
  const first = renderHook(
    /** Mount Vault and roster together to observe 401 refusals. */ () => ({
      vault: useVault("alice"),
      roster: useAgentRoster("alice"),
    }),
    { wrapper: Wrapper },
  );
  try {
    await waitFor(() => {
      expect(epQueue.calls).toHaveLength(1);
      expect(rosterQueue.calls).toHaveLength(1);
    });
    await act(async () => {
      epQueue.calls[0]!.reject(unauthorized);
      rosterQueue.calls[0]!.reject(unauthorized);
    });
    await waitFor(() => {
      expect(first.result.current.vault.endpointsError).toBe(unauthorized);
      expect(first.result.current.roster.error).toBe(unauthorized);
    });
    first.unmount();

    // Wipe cache entries and supply stale complete replica rows before remount.
    client.removeQueries({ queryKey: queryKeys.endpoints("alice") });
    client.removeQueries({ queryKey: queryKeys.agents("alice") });
    zero.endpoints.mockReturnValue([zeroEndpointRow("alice", "STALE ENDPOINT")]);
    zero.verdicts.mockReturnValue(zeroVerdictMarker("alice", "stale-agent"));

    const second = renderHook(
      /** Remount after cache reset while replica still has old complete rows. */ () => ({
        vault: useVault("alice"),
        roster: useAgentRoster("alice"),
      }),
      { wrapper: Wrapper },
    );
    try {
      expect(second.result.current.vault.resources.endpoints).toBeUndefined();
      expect(second.result.current.vault.endpointsError).toBe(unauthorized);
      expect(second.result.current.roster.data).toBeUndefined();
      expect(second.result.current.roster.error).toBe(unauthorized);

      await waitFor(() => {
        expect(epQueue.calls).toHaveLength(2);
        expect(rosterQueue.calls).toHaveLength(2);
      });
      await act(async () => {
        epQueue.calls[1]!.resolve([restEndpoint("REAUTHORIZED ENDPOINT")]);
        rosterQueue.calls[1]!.resolve(api.agentVerdictsFromWire([wireVerdict("reauthorized-agent", "available")]));
      });
      await waitFor(() => {
        expect(second.result.current.vault.endpointsError).toBeNull();
        expect(second.result.current.vault.resources.endpoints).toBeDefined();
        expect(second.result.current.roster.error).toBeNull();
        expect(second.result.current.roster.data).toBeDefined();
      });
    } finally {
      second.unmount();
    }
  } finally {
    client.clear();
  }
});

it("keeps opt-in feeds disabled during withdrawal and preserves empty-list and pending contracts", async () => {
  const revokedAt = Date.now();
  zero.credentials.mockReturnValue({ zeroReadRevokedAt: revokedAt });
  zero.options.mockReturnValue({ zeroReadRevokedAt: revokedAt });
  zero.endpoints.mockReturnValue([]);

  const creds = vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const opts = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
  const roster = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });

  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(
    /** Mount useVault with default opt-in flags (options, usage, roster all false). */ () => useVault("alice"),
    { wrapper: Wrapper },
  );
  try {
    await waitFor(() => expect(creds).toHaveBeenCalledOnce());
    await waitFor(() => {
      expect(vault.result.current.resources.credentials).toEqual([]);
      expect(vault.result.current.isLoading).toBe(false);
    });
    expect(opts).not.toHaveBeenCalled();
    expect(usage).not.toHaveBeenCalled();
    expect(roster).not.toHaveBeenCalled();

    // Pending contract: ZERO_PENDING keeps isLoading true without firing REST.
    zero.credentials.mockReturnValue(ZERO_PENDING);
    vault.rerender();
    expect(vault.result.current.isLoading).toBe(true);
    expect(creds).toHaveBeenCalledOnce();
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("scopes options withdrawal without resetting unaffected feeds and preserves empty credentials list", async () => {
  const revokedAt = Date.now();
  zero.credentials.mockReturnValue([]);
  zero.options.mockReturnValue({ zeroReadRevokedAt: revokedAt });
  zero.endpoints.mockReturnValue([]);

  const creds = vi.spyOn(api, "fetchCredentials").mockResolvedValue([restCredential("REST CRED")]);
  const opts = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([restOption("REST OPT")]);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([restUsage("REST USAGE")]);

  const { Wrapper, client } = liveWrapper();
  const vault = renderHook(
    /** Mount Vault with empty credentials and withdrawn options. */ () => useVault("alice", {
      credentialOptions: true,
      credentialUsage: true,
    }),
    { wrapper: Wrapper },
  );
  try {
    await waitFor(() => expect(opts).toHaveBeenCalledOnce());
    await waitFor(() => expect(vault.result.current.resources.credentialOptions).toMatchObject([{ label: "REST OPT" }]));
    expect(vault.result.current.resources.credentials).toEqual([]);
    expect(vault.result.current.resources.credentialUsage).toEqual([]);
    expect(creds).not.toHaveBeenCalled();
    expect(usage).not.toHaveBeenCalled();

    // Non-empty credentials depend on options.displayFacts, so metadata falls back while usage stays on Zero.
    zero.credentials.mockReturnValue([zeroCredentialRow("alice", "Zero Cred")]);
    vault.rerender();
    await waitFor(() => expect(creds).toHaveBeenCalledOnce());
    await waitFor(() => expect(vault.result.current.resources.credentials).toMatchObject([{ label: "REST CRED" }]));
    expect(vault.result.current.resources.credentialUsage).toMatchObject([{ detail: "Zero Cred usage" }]);
    expect(usage).not.toHaveBeenCalled();
  } finally {
    vault.unmount();
    client.clear();
  }
});

it("persists an agent roster 403 received on an in-mount disconnect handoff across remount and stale replica callbacks", async () => {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  const forbidden = new api.ApiRequestError("Roster forbidden", 403);
  const rosterQueue = deferredQueue<Awaited<ReturnType<typeof api.fetchAgentVerdicts>>>();
  vi.spyOn(api, "fetchAgentVerdicts").mockImplementation((signal) => rosterQueue.enqueue(signal));

  zero.verdicts.mockReturnValue(zeroVerdictMarker("alice", "initial-agent"));
  const { Wrapper } = liveWrapper(client);
  const first = renderHook(/** Mount roster with live Zero verdicts. */ () => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    expect(first.result.current.data?.verdicts).toMatchObject([{ name: "initial-agent" }]);
    // Disconnect triggers an in-mount authority-key REST handoff, which fails with 403.
    zero.verdicts.mockReturnValue(undefined);
    first.rerender();
    await waitFor(() => expect(rosterQueue.calls).toHaveLength(1));
    await act(async () => { rosterQueue.calls[0]!.reject(forbidden); });
    await waitFor(() => expect(first.result.current.error).toBe(forbidden));
    first.unmount();

    // Remount with stale complete replica rows on the base key: refusal must survive with consistent error status and no extra reset sweep.
    const removeSpy = vi.spyOn(client, "removeQueries");
    zero.verdicts.mockReturnValue(zeroVerdictMarker("alice", "stale-agent"));
    const second = renderHook(/** Remount roster after authority-key 403 refusal. */ () => useAgentRoster("alice"), { wrapper: Wrapper });
    try {
      expect(second.result.current.data).toBeUndefined();
      expect(second.result.current.error).toBe(forbidden);
      expect(second.result.current.status).toBe("error");
      expect(second.result.current.isError).toBe(true);
      expect(second.result.current.isSuccess).toBe(false);
      expect(second.result.current.isPending).toBe(false);
      await waitFor(() => expect(rosterQueue.calls).toHaveLength(2));
      expect(removeSpy).not.toHaveBeenCalled();
      zero.verdicts.mockReturnValue(undefined);
      second.rerender();
      await act(async () => {
        rosterQueue.calls[1]!.resolve(api.agentVerdictsFromWire([wireVerdict("recovered-agent", "available")]));
      });
      await waitFor(() => {
        expect(second.result.current.error).toBeNull();
        expect(second.result.current.data?.verdicts).toMatchObject([{ name: "recovered-agent" }]);
      });
    } finally {
      second.unmount();
    }
  } finally {
    client.clear();
  }
});

it("preserves the Zero fallback marker when an older REST request completes while Zero is authoritative (T=100/200/250 race)", async () => {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  const credQueue = deferredQueue<readonly Credential[]>();
  vi.spyOn(api, "fetchCredentials").mockImplementation((signal) => credQueue.enqueue(signal));
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);

  // T=100: mount offline so an older REST credential request starts.
  zero.credentials.mockReturnValue(undefined);
  zero.options.mockReturnValue(zeroOptionsRow("Zero Options"));
  zero.endpoints.mockReturnValue([]);

  const { Wrapper } = liveWrapper(client);
  const first = renderHook(/** Mount Vault while offline so a pre-Zero REST request starts. */ () => useVault("alice"), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(credQueue.calls).toHaveLength(1));

    // T=200: Zero becomes authoritative while the T=100 REST request is still in flight.
    zero.credentials.mockReturnValue([zeroCredentialRow("alice", "Live Zero Cred")]);
    first.rerender();
    expect(first.result.current.resources.credentials).toMatchObject([{ label: "Live Zero Cred" }]);

    // T=250: the older T=100 REST request resolves while Zero is still authoritative.
    await act(async () => { credQueue.calls[0]!.resolve([restCredential("STALE PRE-ZERO REST")]); });
    expect(first.result.current.resources.credentials).toMatchObject([{ label: "Live Zero Cred" }]);
    first.unmount();

    // Offline remount within staleTime must still reset the T=250 pre-Zero cache and start a fresh REST read.
    zero.credentials.mockReturnValue(undefined);
    const second = renderHook(/** Remount offline within staleTime after the T=100/200/250 race. */ () => useVault("alice"), { wrapper: Wrapper });
    try {
      expect(second.result.current.resources.credentials).toBeUndefined();
      await waitFor(() => expect(credQueue.calls).toHaveLength(2));
      await act(async () => { credQueue.calls[1]!.resolve([restCredential("FRESH POST-RACE REST")]); });
      await waitFor(() => {
        expect(second.result.current.resources.credentials).toMatchObject([{ label: "FRESH POST-RACE REST" }]);
      });
    } finally {
      second.unmount();
    }
  } finally {
    client.clear();
  }
});

it("recovers useAgentRoster cleanly after a late base-key 403 and ignores any late pre-refusal 200 on the single canonical key", async () => {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  const rosterQueue = deferredQueue<Awaited<ReturnType<typeof api.fetchAgentVerdicts>>>();
  vi.spyOn(api, "fetchAgentVerdicts").mockImplementation((signal) => rosterQueue.enqueue(signal));

  // Start offline so a base-key REST request is in flight when Zero answers.
  zero.verdicts.mockReturnValue(undefined);
  const { Wrapper } = liveWrapper(client);
  const hook = renderHook(/** Mount useAgentRoster across offline -> Zero -> late 403 -> recovery. */ () => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(rosterQueue.calls).toHaveLength(1));

    // Zero answers while request 0 is still in flight.
    zero.verdicts.mockReturnValue(zeroVerdictMarker("alice", "zero-agent"));
    hook.rerender();
    expect(hook.result.current.data?.verdicts).toMatchObject([{ name: "zero-agent" }]);

    // Request 0 rejects late with 403 -> roster must mask Zero and start a recovery read on the same canonical key.
    const forbidden = new api.ApiRequestError("Roster forbidden", 403);
    await act(async () => { rosterQueue.calls[0]!.reject(forbidden); });
    await waitFor(() => {
      expect(hook.result.current.error).toBe(forbidden);
      expect(hook.result.current.data).toBeUndefined();
      expect(rosterQueue.calls).toHaveLength(2);
    });

    // Recovery read succeeds -> refusal lifts immediately even while Zero still holds rows (no stale base-key 403 shadow).
    await act(async () => {
      rosterQueue.calls[1]!.resolve(api.agentVerdictsFromWire([wireVerdict("recovered-agent", "available")]));
    });
    await waitFor(() => {
      expect(hook.result.current.error).toBeNull();
      expect(hook.result.current.isError).toBe(false);
      expect(hook.result.current.data?.verdicts).toMatchObject([{ name: "zero-agent" }]);
    });

    // Verify only the single canonical key exists in QueryCache (no ephemeral authority child keys).
    const agentCacheKeys = client.getQueryCache().getAll().map(/** Extract query key. */ (q) => q.queryKey).filter(/** Select agent keys. */ (k) => k[0] === "agents");
    expect(agentCacheKeys).toEqual([queryKeys.agents("alice")]);
  } finally {
    hook.unmount();
    client.clear();
  }
});

it("keeps an active roster 403 refused even when an older sibling/pre-handoff request resolves late with 200", async () => {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  const rosterQueue = deferredQueue<Awaited<ReturnType<typeof api.fetchAgentVerdicts>>>();
  vi.spyOn(api, "fetchAgentVerdicts").mockImplementation((signal) => rosterQueue.enqueue(signal));

  // Mount two readers so request 0 stays observed (not cancelled by unmount) when reader 1 hands off to an authority key.
  zero.verdicts.mockReturnValue(undefined);
  const { Wrapper } = liveWrapper(client);
  const readerA = renderHook(/** Hold an in-flight base-key request. */ () => useAgentRoster("alice"), { wrapper: Wrapper });
  const readerB = renderHook(/** Transition through Zero to trigger handoff while request 0 is still open. */ () => useAgentRoster("alice"), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(rosterQueue.calls).toHaveLength(1));

    // Reader B transitions through Zero then disconnects; request 0 is still in flight on the base key.
    zero.verdicts.mockReturnValue(zeroVerdictMarker("alice", "zero-agent"));
    readerB.rerender();
    expect(readerB.result.current.data?.verdicts).toMatchObject([{ name: "zero-agent" }]);

    zero.verdicts.mockReturnValue(undefined);
    readerB.rerender();
    // Wait for the handoff reset (cancel -> reset -> remove) to finish and open the fresh post-handoff request.
    await waitFor(() => {
      expect(rosterQueue.calls[0]!.signal?.aborted).toBe(true);
      expect(rosterQueue.calls.length).toBeGreaterThanOrEqual(2);
      expect(rosterQueue.calls.at(-1)!.signal?.aborted).toBe(false);
    });
    // Resolve every open post-handoff request (resetQueries starts an interim refetch before removeQueries opens the final one).
    await act(async () => {
      for (let i = 1; i < rosterQueue.calls.length; i += 1) {
        rosterQueue.calls[i]!.resolve(api.agentVerdictsFromWire([wireVerdict("prior-authorized", "available")]));
      }
    });
    await waitFor(() => {
      for (let i = 1; i < rosterQueue.calls.length; i += 1) {
        rosterQueue.calls[i]!.resolve(api.agentVerdictsFromWire([wireVerdict("prior-authorized", "available")]));
      }
      expect(readerB.result.current.data?.verdicts).toMatchObject([{ name: "prior-authorized" }]);
    });

    const beforeForbidden = rosterQueue.calls.length;
    await act(async () => {
      void client.refetchQueries({ queryKey: queryKeys.agents("alice"), exact: false });
    });
    await waitFor(() => expect(rosterQueue.calls.length).toBeGreaterThan(beforeForbidden));
    const forbidden = new api.ApiRequestError("Roster denied", 403);
    await act(async () => {
      for (let i = beforeForbidden; i < rosterQueue.calls.length; i += 1) rosterQueue.calls[i]!.reject(forbidden);
    });
    await waitFor(() => expect(readerB.result.current.error).toBe(forbidden));

    // Now the older pre-handoff request 0 resolves late with 200.
    await act(async () => {
      rosterQueue.calls[0]!.resolve(api.agentVerdictsFromWire([wireVerdict("stale-sibling-agent", "available")]));
    });

    // A transient 503 after the late pre-handoff 200 must keep the 403 refusal active and never expose retained rows.
    const beforeUnavailable = rosterQueue.calls.length;
    await act(async () => {
      void client.refetchQueries({ queryKey: queryKeys.agents("alice"), exact: false });
    });
    await waitFor(() => expect(rosterQueue.calls.length).toBeGreaterThan(beforeUnavailable));
    const unavailable = new api.ApiRequestError("Unavailable", 503);
    await act(async () => {
      for (let i = beforeUnavailable; i < rosterQueue.calls.length; i += 1) rosterQueue.calls[i]!.reject(unavailable);
    });
    await waitFor(() => expect(readerB.result.current.isError).toBe(true));
    expect(readerB.result.current.data).toBeUndefined();
    zero.verdicts.mockReturnValue(zeroVerdictMarker("alice", "stale-after-503"));
    readerB.rerender();
    expect(readerB.result.current.data).toBeUndefined();
    expect(readerB.result.current.isError).toBe(true);
  } finally {
    readerA.unmount();
    readerB.unmount();
    client.clear();
  }
});

it("does not blanket-invalidate healthy Vault feeds when an unrelated provider revocation is set", async () => {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  const creds = vi.spyOn(api, "fetchCredentials").mockResolvedValue([restCredential("REST CRED")]);
  const opts = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([restOption("REST OPT")]);
  const usage = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([restUsage("REST USAGE")]);

  zero.credentials.mockReturnValue([zeroCredentialRow("alice", "Healthy Zero Cred")]);
  zero.options.mockReturnValue(zeroOptionsRow("Healthy Zero Option"));
  zero.endpoints.mockReturnValue([zeroEndpointRow("alice", "Healthy Zero Endpoint")]);

  const { Wrapper } = liveWrapper(client);
  const vault = renderHook(
    /** Mount Vault with healthy Zero rows, then simulate an unrelated provider revocation stamp. */ () => useVault("alice", {
      credentialOptions: true,
      credentialUsage: true,
    }),
    { wrapper: Wrapper },
  );
  try {
    expect(vault.result.current.resources.credentials).toMatchObject([{ label: "Healthy Zero Cred" }]);

    // Another page invalidated its Zero client, leaving providerRevokedAt stamped while Vault rows stay healthy.
    zero.providerRevokedAt.mockReturnValue(Date.now());
    vault.rerender();

    expect(vault.result.current.resources.credentials).toMatchObject([{ label: "Healthy Zero Cred" }]);
    expect(vault.result.current.resources.credentialOptions).toMatchObject([{ label: "Healthy Zero Option" }]);
    expect(vault.result.current.resources.credentialUsage).toMatchObject([{ detail: "Healthy Zero Cred usage" }]);
    expect(vault.result.current.isLoading).toBe(false);
    expect(creds).not.toHaveBeenCalled();
    expect(opts).not.toHaveBeenCalled();
    expect(usage).not.toHaveBeenCalled();
  } finally {
    vault.unmount();
    client.clear();
  }
});
