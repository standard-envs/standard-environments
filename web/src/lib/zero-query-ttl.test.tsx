import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "@/data/client";
import { useAgentRoster, usePickerRoster, useVault } from "@/data/hooks";
import { ReadIntentPrefetch } from "@/components/read-intent-prefetch";
import { installFakeEventSource, liveWrapper } from "./live-events.test-support";
import { useHumanReviewEvents } from "./use-human-review-events";
import { useZeroLeaderboardPage } from "./zero-leaderboard-page";
import * as zeroReads from "./zero-reads";
import { syncJwt } from "./zero-reads.test-support";

const UUID = "0b7a3c2e-1d4f-4a5b-8c6d-7e8f9a0b1c2d";
const TTL_UNIT_MS: Record<string, number> = { s: 1_000, m: 60_000, h: 3_600_000, d: 86_400_000, y: 31_536_000_000 };

/** Parse Zero's TTL option the same way `@rocicorp/zero` `parseTTL` does: numbers are ms, strings take a unit. */
function parseZeroTtlMs(ttl: unknown): number {
  if (ttl === undefined) return 300_000;
  if (typeof ttl === "number") return Number.isNaN(ttl) ? 0 : !Number.isFinite(ttl) || ttl < 0 ? -1 : ttl;
  if (ttl === "none") return 0;
  if (ttl === "forever") return -1;
  if (typeof ttl === "string") {
    const unit = TTL_UNIT_MS[ttl.at(-1) ?? ""];
    if (unit) return Number(ttl.slice(0, -1)) * unit;
  }
  throw new Error(`Unexpected Zero TTL: ${String(ttl)}`);
}

type MaterializeRecord = { readonly kind: "materialize" | "preload"; readonly name: string; readonly ttl: unknown };
type ActiveView = { readonly name: string; readonly ttlMs: number; readonly listener: (value: unknown, resultType: string) => void; active: boolean };

const harness = vi.hoisted(() => ({
  calls: [] as MaterializeRecord[],
  views: [] as ActiveView[],
  got: new Map<string, { value: unknown; empty: unknown }>(),
  pendingEvictions: new Map<string, { expireAt: number; empty: unknown; timer?: ReturnType<typeof setTimeout> }>(),
  rttMs: 15,
  evictTimers: new Set<ReturnType<typeof setTimeout>>(),
}));

/** Tag every Zero query builder with its `namespace.method` name for per-hook TTL assertions. */
function makeNamedQueries() {
  return new Proxy({} as Record<string, Record<string, (args?: unknown) => unknown>>, {
    get: (_root, namespace) => new Proxy({}, {
      get: (_ns, method) => (args?: unknown) => ({ query: `${String(namespace)}.${String(method)}`, args }),
    }),
  });
}

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "alice", email: "alice@example.test", role: "admin" } }),
}));
vi.mock("../../../services/zero/src/schema", () => ({ schema: {} }));
vi.mock("../../../services/zero/src/queries", async (original) => ({
  ...(await original<typeof import("../../../services/zero/src/queries")>()),
  queries: makeNamedQueries(),
}));
vi.mock("@rocicorp/zero", async (original) => ({
  ...(await original<typeof import("@rocicorp/zero")>()),
  Zero: class {
    connection = {
      connect: vi.fn(),
      state: {
        current: { name: "connected" },
        /** Report no further connection transitions after mount. */
        subscribe: () => () => {},
      },
    };
    /** Record each materialize call, hydrate got queries immediately, and schedule server TTL eviction on destroy. */
    materialize(query: { query?: string }, options?: { ttl?: unknown }) {
      const name = query?.query ?? JSON.stringify(query);
      const ttl = options?.ttl;
      const ttlMs = parseZeroTtlMs(ttl);
      harness.calls.push({ kind: "materialize", name, ttl });
      let record: ActiveView | undefined;
      return {
        /** Attach one listener and immediately hydrate if the query is still in `gotQueries`. */
        addListener(listener: (value: unknown, resultType: string) => void) {
          record = { name, ttlMs, listener, active: true };
          harness.views.push(record);
          const cached = harness.got.get(name);
          if (cached) listener(cached.value, "complete");
          return /** Detach this listener on cleanup. */ () => {
            if (record) record.active = false;
          };
        },
        /** On destroy, simulate Zero 1.12 `del` + server inactivity TTL expiry with an in-flight eviction poke. */
        destroy() {
          if (record) record.active = false;
          const cached = harness.got.get(name);
          if (!cached || ttlMs < 0) return;
          const stillOpen = harness.views.some(/** Keep server query active if another view holds it. */ (v) => v.active && v.name === name);
          if (stillOpen) return;
          const prior = harness.pendingEvictions.get(name);
          if (prior?.timer) clearTimeout(prior.timer);
          const timer = setTimeout(() => {
            harness.evictTimers.delete(timer);
            // Model Zero 1.12 ReplicacheImpl.maybeEndPull: rows flush with `complete` before `g/` watch runs.
            const live = harness.views.filter(/** Deliver the in-flight eviction poke to remounted views. */ (v) => v.active && v.name === name);
            harness.got.delete(name);
            harness.pendingEvictions.delete(name);
            for (const view of live) view.listener(cached.empty, "complete");
          }, ttlMs + harness.rttMs);
          harness.evictTimers.add(timer);
          harness.pendingEvictions.set(name, { expireAt: Date.now() + ttlMs, empty: cached.empty, timer });
        },
      };
    }
    /** Record each preload call and its TTL option. */
    preload(query: { query?: string }, options?: { ttl?: unknown }) {
      const name = query?.query ?? JSON.stringify(query);
      harness.calls.push({ kind: "preload", name, ttl: options?.ttl });
      return { cleanup: vi.fn(), complete: Promise.resolve(), cached: Promise.resolve() };
    }
    /** Close the fake replica cleanly. */
    close() { return Promise.resolve(); }
  },
}));

afterEach(() => {
  for (const timer of harness.evictTimers) clearTimeout(timer);
  harness.evictTimers.clear();
  harness.calls.length = 0;
  harness.views.length = 0;
  harness.got.clear();
  harness.pendingEvictions.clear();
  harness.rttMs = 15;
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

/** Stub token minting for `ZeroReadProvider`. */
function stubZeroToken() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    token: syncJwt("sync-jwt", "alice"), expires_at: 9999999999, permissions_generation: 4,
  })));
}

/** Realistic single-credential Vault fixtures matching production wire shapes. */
function vaultFixtures() {
  const checkedAt = "2026-12-16T00:00:00.000Z";
  const cred = {
    credentialId: UUID, userId: "alice", provider: "openai", kind: "api_key", label: "primary",
    hint: "sk-...1234", isDefault: true, createdAt: Date.parse(checkedAt), lastUsedAt: null,
    expiresAt: null, revokedAt: null, adminCredentialId: null, displayHealth: "valid",
    displayUnusableReason: null, vaultStatedBalance: null, vaultUsage: null,
  };
  const options = {
    id: "deployment",
    options: [{ provider: "openai", label: "OpenAI", kinds: ["api_key"], delivery: "env" }],
    displayFacts: {
      "openai:api_key": {
        credential_source: "byo_api_key", default_max_concurrency: null, lists_models: true, gateway_env: null,
      },
    },
  };
  const verdicts = [{ userId: "alice", dirtyVersion: null, verdicts: [] }];
  return { cred, options, verdicts };
}

/** Push a complete server snapshot into the fake replica and notify every active view of *name*. */
function deliverComplete(name: string, value: unknown, empty: unknown) {
  harness.got.set(name, { value, empty });
  for (const view of harness.views) {
    if (view.active && view.name === name) view.listener(value, "complete");
  }
}

/** A saved card in the shape written by the pick-card rebuild. */
function savedCard(model: string) {
  const catalog = { state: "credential_derived", choices: [], models_ref: "list" };
  return {
    row: {
      name: "codex", state: "available", credential_provider: "openai", credential_kinds: ["oauth_subscription"],
      satisfying_credential_id: UUID, satisfying_credential_source: "byo_oauth", reason: null,
      credential_choices: [{ credential_id: UUID, kind: "oauth_subscription", source: "byo_oauth", label: "primary", preferred: false, model_catalog: catalog }],
      routing: { classification: "subscription-cli", routing_mechanism: "external_cli", accepted_providers: [],
        model_name_separator: null, credential_channel: "undetermined", source_sha256: null, gateway_blocker: null,
        gateway_smoke_proven: false, gateway_smoke_model: null, evidence_freshness: "fresh", evidence_error: null },
      harness_versions: { versions: ["2.0.0"], newest_version: "2.0.0", synced_at: null },
      model_routes: [], model_catalog: catalog,
    },
    shared_models: { list: [{ provider_model_id: model, harbor_model_name: `openai/${model}`, display_name: model, is_free: false, available: true }] },
    credential_ids: [UUID],
  };
}

const SAVED_PICK = [{ harness: "codex", credentialId: UUID }];

/** Keep the list's verdict subscription alive across a picker detail visit. */
function PickerList() {
  useAgentRoster("alice", true);
  return <span>list</span>;
}

/** Show the model the saved picker actually receives. */
function PickerDetail({ picks = SAVED_PICK }: { picks?: typeof SAVED_PICK }) {
  const picker = usePickerRoster("alice", picks, true);
  return <span data-testid="picker-model">{picker.rows.get("codex")?.modelCatalog.models?.[0]?.providerModelId}</span>;
}

it("keeps a covered saved picker on its card across a 250 ms list visit", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  harness.rttMs = 250;
  stubZeroToken();
  installFakeEventSource();
  const get = vi.spyOn(api, "fetchAgentModels").mockImplementation(() => new Promise(() => {}));
  const verdictGet = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { Wrapper, client } = liveWrapper();
  const marker = (model: string) => [{ userId: "alice", dirtyVersion: null, cards: [{ userId: "alice", harness: "codex", card: savedCard(model) }] }];
  const empty = [{ userId: "alice", dirtyVersion: null, cards: [] }];
  const page = (detail: boolean) => <zeroReads.ZeroReadProvider><PickerList />{detail && <PickerDetail />}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "agentPickCards.own")).toBe(true));
    act(() => {
      deliverComplete("agentVerdicts.list", [{ userId: "alice", dirtyVersion: null, verdicts: [] }], []);
      deliverComplete("agentPickCards.own", marker("first-model"), empty);
    });
    await waitFor(() => expect(screen.getByTestId("picker-model")).toHaveTextContent("first-model"));
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    view.rerender(page(true));
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "agentPickCards.own")).toBe(true));
    await act(async () => { await vi.advanceTimersByTimeAsync(61); });
    expect(get).not.toHaveBeenCalled();
    expect(verdictGet).not.toHaveBeenCalled();
    act(() => deliverComplete("agentPickCards.own", marker("second-model"), empty));
    await waitFor(() => expect(screen.getByTestId("picker-model")).toHaveTextContent("second-model"));
  } finally {
    view.unmount();
    client.clear();
  }
});

it("immediately reads a saved picker when a complete clean marker lacks its card", async () => {
  stubZeroToken();
  installFakeEventSource();
  const get = vi.spyOn(api, "fetchAgentModels").mockImplementation(() => new Promise(() => {}));
  const { Wrapper, client } = liveWrapper();
  const view = render(<zeroReads.ZeroReadProvider><PickerDetail /></zeroReads.ZeroReadProvider>, { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "agentPickCards.own")).toBe(true));
    act(() => {
      deliverComplete("agentVerdicts.list", [{ userId: "alice", dirtyVersion: null, verdicts: [] }], []);
      deliverComplete("agentPickCards.own", [{ userId: "alice", dirtyVersion: null, cards: [] }], []);
    });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  } finally {
    view.unmount();
    client.clear();
  }
});

it("does not restore a withdrawn picker card changed while unmounted within the TTL", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  const get = vi.spyOn(api, "fetchAgentModels").mockImplementation(() => new Promise(() => {}));
  const { Wrapper, client } = liveWrapper();
  const empty = [{ userId: "alice", dirtyVersion: null, cards: [] }];
  const page = (detail: boolean) => <zeroReads.ZeroReadProvider><PickerList />{detail && <PickerDetail />}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "agentPickCards.own")).toBe(true));
    act(() => {
      deliverComplete("agentVerdicts.list", [{ userId: "alice", dirtyVersion: null, verdicts: [] }], []);
      deliverComplete("agentPickCards.own", [{ userId: "alice", dirtyVersion: null, cards: [{ userId: "alice", harness: "codex", card: savedCard("old-model") }] }], empty);
    });
    await waitFor(() => expect(screen.getByTestId("picker-model")).toHaveTextContent("old-model"));
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    act(() => deliverComplete("agentPickCards.own", empty, empty));
    view.rerender(page(true));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("picker-model")).not.toHaveTextContent("old-model");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("reads REST for a pick moved to an uncovered credential while unmounted within the TTL", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  const get = vi.spyOn(api, "fetchAgentModels").mockImplementation(() => new Promise(() => {}));
  const { Wrapper, client } = liveWrapper();
  const missingCredential = "22222222-2222-4222-8222-222222222222";
  const empty = [{ userId: "alice", dirtyVersion: null, cards: [] }];
  const page = (picks?: typeof SAVED_PICK) => <zeroReads.ZeroReadProvider><PickerList />{picks && <PickerDetail picks={picks} />}</zeroReads.ZeroReadProvider>;
  const view = render(page(SAVED_PICK), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "agentPickCards.own")).toBe(true));
    const oldCard = savedCard("old-model");
    oldCard.credential_ids.push(missingCredential);
    act(() => {
      deliverComplete("agentVerdicts.list", [{ userId: "alice", dirtyVersion: null, verdicts: [] }], []);
      deliverComplete("agentPickCards.own", [{ userId: "alice", dirtyVersion: null, cards: [{ userId: "alice", harness: "codex", card: oldCard }] }], empty);
    });
    await waitFor(() => expect(screen.getByTestId("picker-model")).toHaveTextContent("old-model"));
    view.rerender(page());
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    act(() => deliverComplete("agentPickCards.own", empty, empty));
    view.rerender(page([{ harness: "codex", credentialId: missingCredential }]));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(get).toHaveBeenCalledWith("codex", expect.anything(), undefined, true, [missingCredential]);
    expect(screen.getByTestId("picker-model")).not.toHaveTextContent("old-model");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("never flashes 0 credentials or withdraws Vault reads on rapid Credentials -> Profile -> Credentials returns", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  stubZeroToken();
  installFakeEventSource();
  const { cred, options, verdicts } = vaultFixtures();
  const fetchOptions = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue(options.options as never);
  const fetchVerdicts = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  const seenStates: string[] = [];

  /** Credentials section mirroring `CredentialsSettingsSection` loading gate and `CredentialVault` count. */
  function Credentials() {
    const vault = useVault("alice", { credentialOptions: true, credentialUsage: true, agentRoster: true });
    const liveCount = vault.resources.credentials?.filter((row) => !row.revokedAt).length ?? 0;
    const label = vault.isLoading || vault.endpointsLoading ? "loading" : `Stored credentials ${liveCount}`;
    if (seenStates.at(-1) !== label) seenStates.push(label);
    return <span data-testid="vault-state">{label}</span>;
  }

  /** Settings shell that unmounts Credentials when Profile is active, keeping `ZeroReadProvider` mounted. */
  const Settings = ({ section }: { section: "credentials" | "profile" }) => (
    <zeroReads.ZeroReadProvider>{section === "credentials" ? <Credentials /> : <span>profile</span>}</zeroReads.ZeroReadProvider>
  );

  const view = render(<Settings section="credentials" />, { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "vault.credentials")).toBe(true));
    act(() => {
      deliverComplete("vault.credentials", [cred], []);
      deliverComplete("vault.endpoints", [], []);
      deliverComplete("vault.options", options, undefined);
      deliverComplete("agentVerdicts.list", verdicts, []);
    });
    expect(screen.getByTestId("vault-state")).toHaveTextContent("Stored credentials 1");

    for (let turn = 0; turn < 2; turn += 1) {
      // Switch to Profile (destroys all 4 views and starts server TTL countdown).
      view.rerender(<Settings section="profile" />);
      // Wait 55 ms on Profile, then return to Credentials while a 60 ms TTL eviction poke is about to land.
      await act(async () => { await vi.advanceTimersByTimeAsync(55); });
      view.rerender(<Settings section="credentials" />);
      await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "vault.credentials")).toBe(true));
      // Advance 50 ms so any in-flight eviction poke from a 60 ms TTL arrives on the remounted views.
      await act(async () => { await vi.advanceTimersByTimeAsync(50); });
      // Simulate the new `put` completing 145 ms later if eviction occurred.
      if (!harness.got.has("vault.credentials")) {
        await act(async () => { await vi.advanceTimersByTimeAsync(145); });
        act(() => {
          deliverComplete("vault.credentials", [cred], []);
          deliverComplete("vault.endpoints", [], []);
          deliverComplete("vault.options", options, undefined);
          deliverComplete("agentVerdicts.list", verdicts, []);
        });
      }
    }

    expect(seenStates).not.toContain("Stored credentials 0");
    expect(fetchOptions).not.toHaveBeenCalled();
    expect(fetchVerdicts).not.toHaveBeenCalled();
  } finally {
    view.unmount();
    client.clear();
  }
});

it("passes a 1-minute TTL (never numeric 60 ms) from every Zero read hook and prefetch site", async () => {
  stubZeroToken();
  const { Wrapper, client } = liveWrapper();

  /** Mount every Zero read hook across `zero-reads.tsx` and its sibling modules to inspect actual `materialize` options. */
  function AllZeroReads() {
    zeroReads.useZeroTrialDisplay(UUID, "agent/trajectory.json", true);
    zeroReads.useZeroDatasets(true);
    zeroReads.useZeroDatasetFacets(true);
    zeroReads.useZeroDatasetFacetCounts("math", null, true);
    zeroReads.useZeroDatasetSearchWords(["alpha"], true);
    zeroReads.useZeroDataset(UUID, true);
    zeroReads.useZeroCustomBenchmark(UUID, true);
    zeroReads.useZeroTaskDisplay(UUID, true);
    zeroReads.useZeroViewerProfile(true);
    zeroReads.useZeroApiKeys(true);
    zeroReads.useZeroGatewayCallDeletion("alice");
    zeroReads.useZeroApiKeyRuns("ge_k_", true);
    zeroReads.useZeroNamedOrgs(true);
    zeroReads.useZeroGithubOrgs(true);
    zeroReads.useZeroGithubOrganizations(true);
    zeroReads.useZeroUsableOrganizations(true);
    zeroReads.useZeroReceivedInvitations(true);
    zeroReads.useZeroOrganizationDetail("acme", true);
    zeroReads.useZeroPeopleAccounts(true);
    zeroReads.useZeroPeopleInvitations(true);
    zeroReads.useZeroPeopleState(true);
    zeroReads.useZeroActivityInFlight(true);
    zeroReads.useZeroActivityInFlightDeltas(true);
    zeroReads.useZeroActivityLaunches(true);
    zeroReads.useZeroComputeUsageIndex(true);
    zeroReads.useZeroComputeUsageMonth("2026-12", true);
    zeroReads.useZeroComputeUsageMarkups(true);
    zeroReads.useZeroComputeUsagePendingMonths("2026-12", true);
    zeroReads.useZeroComputeUsagePendingViews("2026-12", true);
    zeroReads.useZeroComputeUsageAttempts({ month: "2026-12", userId: "alice", sort: "started", limit: 50 }, true);
    zeroReads.useZeroChargeTotals(undefined, true);
    zeroReads.useZeroChargeTotals(UUID, true);
    zeroReads.useZeroChargeRuns({ month: "2026-12", limit: 50 }, true);
    zeroReads.useZeroOrganizationBalance(UUID, true);
    zeroReads.useZeroRepoSources(true);
    zeroReads.useZeroRepoImports(UUID, null, true);
    zeroReads.useZeroAgentVerdicts("alice", false, true);
    zeroReads.useZeroAgentVerdicts("alice", true, true);
    zeroReads.useZeroAgentPickCards("alice", true);
    zeroReads.useZeroVaultCredentials("alice");
    zeroReads.useZeroVaultEndpoints("alice");
    zeroReads.useZeroVaultOptions(true);
    zeroReads.useZeroPluginCards(true);
    zeroReads.useZeroPluginPicks(true);
    zeroReads.useZeroPluginSettings(true);
    zeroReads.useZeroPluginRoleSettings(true);
    zeroReads.useZeroHarnessCatalog(true);
    zeroReads.useZeroPluginSources("run-analysis", true);
    zeroReads.useZeroPluginRuns("run-analysis", undefined, true);
    zeroReads.useZeroPluginConversations("run-analysis", undefined, true);
    zeroReads.useZeroDatasetPipelineDefinitions({ limit: 20, offset: 0 }, true);
    zeroReads.useZeroDatasetPipelineRuns({ limit: 20, offset: 0 }, true);
    zeroReads.useZeroCanonicalMemberPage({ datasetId: UUID, limit: 20 }, true);
    zeroReads.useZeroTaskFacets({ datasetId: UUID, field: "domain" }, true);
    zeroReads.useZeroCustomMemberPage({ benchmarkId: UUID, limit: 20 }, true);
    zeroReads.useZeroCustomMemberList(UUID, true);
    zeroReads.useZeroCommunityBenchmarks(true);
    zeroReads.useZeroBoardParts("board-1", true);
    zeroReads.useZeroCampaign("camp-1", true);
    zeroReads.useZeroCampaignList(true);
    zeroReads.useZeroCampaignCards(["camp-1"], true);
    zeroReads.useZeroCampaignComparison("camp-1", true);
    zeroReads.useZeroCampaignTasks("camp-1", true);
    zeroReads.useZeroJobs(["job-1"], true);
    zeroReads.useZeroRunGroupList({ kind: "dataset", id: UUID }, true);
    zeroReads.useZeroOwnRunGroupList({ kind: "dataset", id: UUID }, true);
    zeroReads.useZeroRunList({}, true);
    zeroReads.useZeroActiveRuns({}, true);
    zeroReads.useZeroRunsByFamily("org/task", true);
    zeroReads.useZeroRunsByIds(["job-1"], true);
    zeroReads.useZeroPersonNames(["alice"]);
    useZeroLeaderboardPage({ datasetId: UUID, groupId: UUID }, true);
    useZeroLeaderboardPage({ benchmarkId: UUID }, true);
    useZeroLeaderboardPage({ settingsId: UUID, owner: "benchmark" }, true);
    useZeroLeaderboardPage({ settingsId: UUID, owner: "dataset" }, true);
    useHumanReviewEvents("group-1", true);
    return (
      <>
        <ReadIntentPrefetch />
        <a href={`/tasks/${UUID}`} data-testid="task-link">task</a>
        <a href={`/trials/${UUID}`} data-testid="trial-link">trial</a>
      </>
    );
  }

  const view = render(
    <zeroReads.ZeroReadProvider><AllZeroReads /></zeroReads.ZeroReadProvider>,
    { wrapper: Wrapper },
  );
  try {
    await waitFor(() => expect(harness.calls.some((c) => c.name === "people.names")).toBe(true));
    fireEvent.pointerOver(screen.getByTestId("task-link"));
    fireEvent.pointerOver(screen.getByTestId("trial-link"));
    await waitFor(() => expect(harness.calls.filter((c) => c.kind === "preload")).toHaveLength(2));

    const zeroTtlNames = new Set([
      "datasetPipelines.definitionCount",
      "datasetPipelines.definitions",
      "datasetPipelines.runCount",
      "datasetPipelines.runs",
    ]);
    const retained = harness.calls.filter((call) => !zeroTtlNames.has(call.name));
    const immediate = harness.calls.filter((call) => zeroTtlNames.has(call.name));

    expect(immediate).toHaveLength(4);
    for (const call of immediate) expect(call.ttl).toBe(0);

    // Every non-zero-TTL read hook and prefetch site must pass a 60_000 ms (1m) TTL, never numeric 60 ms.
    expect(retained.length).toBeGreaterThanOrEqual(82);
    const bad = retained.filter((call) => parseZeroTtlMs(call.ttl) !== 60_000);
    expect(bad).toEqual([]);
  } finally {
    view.unmount();
    client.clear();
  }
});
