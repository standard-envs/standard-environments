import { useCallback } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "@/data/client";
import { queryKeys, useAgentRoster, usePickerRoster, useVault } from "@/data/hooks";
import * as organizationsApi from "@/data/organizations-client";
import { billingOrganizationKeys, useBillingMembers } from "@/data/organizations-hooks";
import { pluginCardsKey, usePluginCards } from "@/data/plugin-cards-hooks";
import * as pluginSettingsApi from "@/data/plugin-settings-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { runGroupsQuery, useRunGroups } from "@/data/run-groups-hooks";
import { ReadIntentPrefetch } from "@/components/read-intent-prefetch";
import { RowLink } from "@/components/ui/row-link";
import { installFakeEventSource, liveWrapper } from "./live-events.test-support";
import { useHumanReviewEvents } from "./use-human-review-events";
import { useZeroLeaderboardPage } from "./zero-leaderboard-page";
import { pageRow } from "./zero-leaderboard-page.test-support";
import * as zeroReads from "./zero-reads";
import { syncJwt } from "./zero-reads.test-support";
import { isKeyAccessRefused } from "./zero-revocation-gate";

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
  useIdentity: () => ({
    identity: { userId: "alice", email: "alice@example.test", role: "admin" },
    capabilities: { isAdmin: true },
  }),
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
function savedCard(model: string, harness = "codex", credentialIds: string[] = [UUID]) {
  const catalog = { state: "credential_derived", choices: [], models_ref: "list" };
  return {
    row: {
      name: harness, state: "available", credential_provider: "openai", credential_kinds: ["oauth_subscription"],
      satisfying_credential_id: UUID, satisfying_credential_source: "byo_oauth", reason: null,
      credential_choices: [{ credential_id: UUID, kind: "oauth_subscription", source: "byo_oauth", label: "primary", preferred: false, model_catalog: catalog }],
      routing: { classification: "subscription-cli", routing_mechanism: "external_cli", accepted_providers: [],
        model_name_separator: null, credential_channel: "undetermined", source_sha256: null, gateway_blocker: null,
        gateway_smoke_proven: false, gateway_smoke_model: null, evidence_freshness: "fresh", evidence_error: null },
      harness_versions: { versions: ["2.0.0"], newest_version: "2.0.0", synced_at: null },
      model_routes: [], model_catalog: catalog,
    },
    shared_models: { list: [{ provider_model_id: model, harbor_model_name: `openai/${model}`, display_name: model, is_free: false, available: true }] },
    credential_ids: credentialIds,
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
  const page = /** Render the list with optional picker detail. */ (detail: boolean) => <zeroReads.ZeroReadProvider><PickerList />{detail && <PickerDetail />}</zeroReads.ZeroReadProvider>;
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
  const page = /** Render the list with optional picker detail. */ (detail: boolean) => <zeroReads.ZeroReadProvider><PickerList />{detail && <PickerDetail />}</zeroReads.ZeroReadProvider>;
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
  const page = /** Show the saved picker with the credentials selected on this visit. */ (picks?: typeof SAVED_PICK) => <zeroReads.ZeroReadProvider><PickerList />{picks && <PickerDetail picks={picks} />}</zeroReads.ZeroReadProvider>;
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

it("warms a link once on movement and still handles keyboard and touch without movement", () => {
  const { Wrapper, client } = liveWrapper();
  const reads = vi.spyOn(client, "prefetchQuery").mockResolvedValue(undefined);
  const view = render(
    <>
      <ReadIntentPrefetch />
      <a href={`/tasks/${UUID}`}><span>Task title</span><span>Task icon</span></a>
      <a href={`/trials/${UUID}/steps`}>Trial</a>
      <a href={`https://elsewhere.test/tasks/${UUID}`}>External</a>
      <RowLink href="/tasks/new">Create</RowLink>
    </>,
    { wrapper: Wrapper },
  );
  const title = screen.getByText("Task title");
  const trial = screen.getByText("Trial");
  try {
    fireEvent.pointerOver(title);
    fireEvent.pointerOver(trial);
    fireEvent.pointerMove(screen.getByText("External"));
    fireEvent.pointerMove(screen.getByText("Create"));
    fireEvent(title, new PointerEvent("pointermove", { bubbles: true, pointerType: "touch" }));
    expect(reads).not.toHaveBeenCalled();

    const lookup = vi.spyOn(title, "closest");
    fireEvent.pointerMove(title);
    fireEvent.pointerMove(title);
    expect(lookup).toHaveBeenCalledTimes(1);
    const icon = screen.getByText("Task icon");
    fireEvent.pointerOut(title, { relatedTarget: icon });
    fireEvent.pointerMove(icon);
    fireEvent.pointerMove(trial);
    fireEvent.pointerMove(trial);
    expect(reads.mock.calls.map(([options]) => options.queryKey)).toEqual([
      ["task-preview-workspace", UUID, "alice"],
      ["trial", UUID, "alice", "detail"],
      ["prepared-display", "alice", UUID, "agent/trajectory.json", "metadata"],
    ]);

    fireEvent.pointerMove(document.body);
    fireEvent.pointerMove(trial);
    expect(reads).toHaveBeenCalledTimes(5);
    fireEvent.focusIn(title);
    expect(reads).toHaveBeenCalledTimes(6);
    fireEvent.touchStart(trial);
    expect(reads).toHaveBeenCalledTimes(8);
    fireEvent.pointerOut(trial, { relatedTarget: null });
    fireEvent.pointerMove(trial);
    expect(reads).toHaveBeenCalledTimes(10);
    view.rerender(<a href={`/tasks/${UUID}`}>After unmount</a>);
    fireEvent.pointerMove(screen.getByText("After unmount"));
    expect(reads).toHaveBeenCalledTimes(10);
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
    zeroReads.useZeroBoardView("board-1", true);
    zeroReads.useZeroLaterParts({ kind: "custom", id: UUID, groupId: UUID, partitionId: null }, "board-1", false, "digest", true);
    zeroReads.useZeroLaterParts({ kind: "custom", id: UUID, groupId: UUID, partitionId: null }, "board-1", true, "digest", true);
    zeroReads.useZeroPublicAnalyze({ kind: "custom", id: UUID, groupId: UUID, partitionId: null }, true);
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
    expect(harness.calls.filter((c) => c.kind === "preload")).toHaveLength(0);
    fireEvent.pointerMove(screen.getByTestId("task-link"));
    fireEvent.pointerMove(screen.getByTestId("trial-link"));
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

/** Production-shaped stored run group summary for `runGroups.forSource` withdrawal tests. */
function storedRunGroupSummary(groupId: string) {
  return {
    group_id: groupId, dataset_id: null, custom_benchmark_id: UUID,
    dataset_manifest_digest: `sha256:${"a".repeat(64)}`, task_set_digest: `sha256:${"b".repeat(64)}`,
    comparison_fingerprint: null, selected_task_count: 1, total_task_count: 1, target_count: 1, n_attempts: 1,
    planned_trial_count: 1, submitted_by: "alice", created_at: "2026-12-16T00:00:00Z", environment: "docker",
    trial_data_visible: true, targets: [{ harness: "codex", model_name: "openai/gpt-6", harness_version: "2.0.0" }],
    progress: { queued_count: 0, running_count: 0, terminal_count: 1, succeeded_count: 1, failed_count: 0, cancelled_count: 0 },
    attempts: { complete_count: 1, scored_count: 1, void_count: 0, unscored_count: 0, total_count: 1 },
    elapsed_seconds: null, cost_usd: null, stockout: null, has_nonterminal_child: false, has_analyzable_slots: false,
  };
}

/** One production-shaped `GET /agents` response row for picker REST fallback tests. */
function restPickerRow(model: string) {
  return {
    name: "codex", state: "available", credentialKinds: ["oauth_subscription"],
    routing: { classification: "subscription-cli", acceptedProviders: [], credentialChannel: "undetermined", evidenceFreshness: "fresh" },
    modelCatalog: { state: "credential_derived", choices: [], models: [{ providerModelId: model }] },
  } as never;
}

it("drops a picker card whose credential coverage is withdrawn while unmounted, keeping a still-covered sibling card", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  const get = vi.spyOn(api, "fetchAgentModels").mockImplementation(() => new Promise(() => {}));
  const { Wrapper, client } = liveWrapper();
  const picks = [{ harness: "codex", credentialId: UUID }, { harness: "claude", credentialId: UUID }];
  const empty = [{ userId: "alice", dirtyVersion: null, cards: [] }];
  /** Show both picked cards' models to verify sibling isolation on coverage withdrawal. */
  function TwoPicks() {
    const picker = usePickerRoster("alice", picks, true);
    return (
      <>
        <span data-testid="codex-model">{picker.rows.get("codex")?.modelCatalog.models?.[0]?.providerModelId}</span>
        <span data-testid="claude-model">{picker.rows.get("claude")?.modelCatalog.models?.[0]?.providerModelId}</span>
      </>
    );
  }
  const page = /** Render the list with optional dual-pick detail. */ (detail: boolean) => <zeroReads.ZeroReadProvider><PickerList />{detail && <TwoPicks />}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "agentPickCards.own")).toBe(true));
    act(() => {
      deliverComplete("agentVerdicts.list", [{ userId: "alice", dirtyVersion: null, verdicts: [] }], []);
      deliverComplete("agentPickCards.own", [{
        userId: "alice", dirtyVersion: null,
        cards: [
          { userId: "alice", harness: "codex", card: savedCard("old-codex", "codex", [UUID]) },
          { userId: "alice", harness: "claude", card: savedCard("claude-model", "claude", [UUID]) },
        ],
      }], empty);
    });
    await waitFor(() => expect(screen.getByTestId("codex-model")).toHaveTextContent("old-codex"));
    expect(screen.getByTestId("claude-model")).toHaveTextContent("claude-model");
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    // Codex card still offers UUID in credential_choices, but its credential_ids no longer covers UUID.
    act(() => deliverComplete("agentPickCards.own", [{
      userId: "alice", dirtyVersion: null,
      cards: [
        { userId: "alice", harness: "codex", card: savedCard("old-codex", "codex", []) },
        { userId: "alice", harness: "claude", card: savedCard("claude-model", "claude", [UUID]) },
      ],
    }], empty));
    view.rerender(page(true));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(get).toHaveBeenCalledWith("codex", expect.anything(), undefined, true, [UUID]);
    expect(screen.getByTestId("codex-model")).not.toHaveTextContent("old-codex");
    expect(screen.getByTestId("claude-model")).toHaveTextContent("claude-model");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("drops a shown picker card on live clean-marker withdrawal without dropping a later REST row on remount", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  let resolveRest!: (row: never) => void;
  const get = vi.spyOn(api, "fetchAgentModels").mockImplementation(() => new Promise((resolve) => { resolveRest = resolve; }));
  const { Wrapper, client } = liveWrapper();
  const empty = [{ userId: "alice", dirtyVersion: null, cards: [] }];
  const page = /** Render the list with optional picker detail. */ (detail: boolean) => <zeroReads.ZeroReadProvider><PickerList />{detail && <PickerDetail />}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "agentPickCards.own")).toBe(true));
    act(() => {
      deliverComplete("agentVerdicts.list", [{ userId: "alice", dirtyVersion: null, verdicts: [] }], []);
      deliverComplete("agentPickCards.own", [{ userId: "alice", dirtyVersion: null, cards: [{ userId: "alice", harness: "codex", card: savedCard("old-model") }] }], empty);
    });
    await waitFor(() => expect(screen.getByTestId("picker-model")).toHaveTextContent("old-model"));
    act(() => deliverComplete("agentPickCards.own", empty, empty));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("picker-model")).not.toHaveTextContent("old-model");
    act(() => resolveRest(restPickerRow("rest-model")));
    await waitFor(() => expect(screen.getByTestId("picker-model")).toHaveTextContent("rest-model"));
    // Remounting while the clean marker still has no card keeps the REST row while refreshing.
    get.mockImplementation(() => new Promise(() => {}));
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    view.rerender(page(true));
    await waitFor(() => expect(screen.getByTestId("picker-model")).toHaveTextContent("rest-model"));
  } finally {
    view.unmount();
    client.clear();
  }
});

it("marks useZeroDisplay reads withdrawn when a row is removed while unmounted within the TTL", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  const { Wrapper, client } = liveWrapper();
  /** Report display-reader state for two distinct single-row Zero reads. */
  function DisplayProbe() {
    const trial = zeroReads.useZeroTrialDisplay(UUID, "agent/trajectory.json", true);
    const org = zeroReads.useZeroOrganizationDetail(UUID, true);
    const label = /** Classify one display answer for assertion. */ (value: unknown) => zeroReads.isZeroRevoked(value) ? "revoked" : value === "pending" ? "pending" : value ? "row" : "empty";
    return <span data-testid="display-state">{`${label(trial)}:${label(org)}`}</span>;
  }
  const page = /** Toggle DisplayProbe mount under one ZeroReadProvider. */ (open: boolean) => <zeroReads.ZeroReadProvider>{open ? <DisplayProbe /> : <span>away</span>}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "trials.display")).toBe(true));
    act(() => {
      deliverComplete("trials.display", { trialId: UUID, state: "ready" }, undefined);
      deliverComplete("billingOrganizations.detail", { organizationId: UUID, name: "Acme", kind: "shared", createdAt: 1, members: [], invitations: [] }, undefined);
    });
    expect(screen.getByTestId("display-state")).toHaveTextContent("row:row");
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    act(() => {
      deliverComplete("trials.display", undefined, undefined);
      deliverComplete("billingOrganizations.detail", undefined, undefined);
    });
    view.rerender(page(true));
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "trials.display")).toBe(true));
    expect(screen.getByTestId("display-state")).toHaveTextContent("revoked:revoked");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("marks useZeroRows reads withdrawn across unmount within the TTL for initial, non-empty, pending, and inline-open readers", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  const { Wrapper, client } = liveWrapper();
  const source = { kind: "custom", id: UUID } as const;
  const pickInline = /** Identity picker for the inline-open regression probe. */ (row: { id: string }) => row;
  /** Report list-reader state across all non-`emptyIsAnswer: true` modes plus a per-mount inline opener. */
  function RowsProbe() {
    const groups = zeroReads.useZeroRunGroupList(source, true);
    const plugins = zeroReads.useZeroPluginCards(true);
    const verdicts = zeroReads.useZeroAgentVerdicts("alice", false, true);
    const openInline = useCallback(
      /** Rebuilt per mount to prove client seen tracking keys by scope string, not function identity. */
      (zero: Parameters<Parameters<typeof zeroReads.useZeroRows<{ id: string }>>[1]>[0], id: string) =>
        zero.materialize({ query: "inline.probe", args: { id } } as never, { ttl: "1m" }) as never,
      [],
    );
    const inline = zeroReads.useZeroRows<{ id: string }>("inline-id", openInline, pickInline, true, { read: "inline.probe" });
    const label = /** Classify one list answer for assertion. */ (value: unknown) => zeroReads.isZeroRevoked(value) ? "revoked" : value === "pending" ? "pending" : Array.isArray(value) ? `rows:${value.length}` : "empty";
    return <span data-testid="rows-state">{`${label(groups)}|${label(plugins)}|${label(verdicts)}|${label(inline)}`}</span>;
  }
  const page = /** Toggle RowsProbe mount under one ZeroReadProvider. */ (open: boolean) => <zeroReads.ZeroReadProvider>{open ? <RowsProbe /> : <span>away</span>}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "inline.probe")).toBe(true));
    act(() => {
      deliverComplete("runGroups.forSource", [{ groupId: UUID, summary: storedRunGroupSummary(UUID) }], []);
      deliverComplete("runGroups.idsForSource", [{ groupId: UUID }], []);
      deliverComplete("plugins.cards", [{ plugin: "run-analysis", launch: "everyone", card: {} }], []);
      deliverComplete("agentVerdicts.list", [{ userId: "alice", dirtyVersion: null, verdicts: [] }], []);
      deliverComplete("inline.probe", [{ id: "1" }], []);
    });
    expect(screen.getByTestId("rows-state")).toHaveTextContent("rows:1|rows:1|rows:1|rows:1");
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    act(() => {
      deliverComplete("runGroups.forSource", [], []);
      deliverComplete("runGroups.idsForSource", [], []);
      deliverComplete("plugins.cards", [], []);
      deliverComplete("agentVerdicts.list", [], []);
      deliverComplete("inline.probe", [], []);
    });
    view.rerender(page(true));
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "inline.probe")).toBe(true));
    expect(screen.getByTestId("rows-state")).toHaveTextContent("revoked|revoked|revoked|revoked");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("sets freshAfter on useZeroLeaderboardPage when a stored page is withdrawn while unmounted within the TTL", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  const { Wrapper, client } = liveWrapper();
  /** Report the leaderboard page reader's revocation boundary and cold-no-row state. */
  function BoardProbe() {
    const live = useZeroLeaderboardPage({ benchmarkId: UUID }, true);
    return <span data-testid="board-state">{`${live.page ? "page" : "none"}:${live.freshAfter > 0 ? "withdrawn" : "fresh0"}:${live.coldNoRow ? "cold" : "warm"}`}</span>;
  }
  const page = /** Toggle BoardProbe mount under one ZeroReadProvider. */ (open: boolean) => <zeroReads.ZeroReadProvider>{open ? <BoardProbe /> : <span>away</span>}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "leaderboards.page")).toBe(true));
    act(() => deliverComplete("leaderboards.page", pageRow({ benchmarkId: UUID, groupId: null, partitionId: null }), undefined));
    expect(screen.getByTestId("board-state")).toHaveTextContent("page:fresh0:warm");
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    act(() => deliverComplete("leaderboards.page", undefined, undefined));
    view.rerender(page(true));
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "leaderboards.page")).toBe(true));
    expect(screen.getByTestId("board-state")).toHaveTextContent("none:withdrawn:warm");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("masks cached REST members in useBillingMembers when billingOrganizations.detail is withdrawn while unmounted within the TTL", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  let resolveMembers!: (value: organizationsApi.BillingMembers) => void;
  const get = vi.spyOn(organizationsApi, "fetchBillingMembers").mockImplementation(() => new Promise((resolve) => { resolveMembers = resolve; }));
  const { Wrapper, client } = liveWrapper();
  client.setQueryData<organizationsApi.BillingMembers>(billingOrganizationKeys.members(UUID), {
    members: [{ userId: "alice", displayName: "Cached Alice", role: "owner" }], invitations: [],
  });
  /** Render the first visible billing member's name. */
  function MembersProbe() {
    const { data } = useBillingMembers(UUID, true);
    return <span data-testid="member-name">{data?.members[0]?.displayName ?? "empty"}</span>;
  }
  const page = /** Toggle MembersProbe mount under one ZeroReadProvider. */ (open: boolean) => <zeroReads.ZeroReadProvider>{open ? <MembersProbe /> : <span>away</span>}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "billingOrganizations.detail")).toBe(true));
    act(() => {
      deliverComplete("billingOrganizations.detail", {
        organizationId: UUID, name: "Acme", kind: "shared", createdAt: 1,
        members: [{ organizationId: UUID, userId: "alice", role: "owner", createdAt: 1, user: { displayName: "Live Alice" } }],
        invitations: [],
      }, undefined);
      deliverComplete("billingOrganizations.invitations", [], []);
    });
    expect(screen.getByTestId("member-name")).toHaveTextContent("Live Alice");
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    act(() => deliverComplete("billingOrganizations.detail", undefined, undefined));
    view.rerender(page(true));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1), { timeout: 250 });
    expect(screen.getByTestId("member-name")).toHaveTextContent("empty");
    act(() => resolveMembers({ members: [{ userId: "alice", displayName: "Fresh Alice", role: "owner" }], invitations: [] }));
    await waitFor(() => expect(screen.getByTestId("member-name")).toHaveTextContent("Fresh Alice"));
  } finally {
    view.unmount();
    client.clear();
  }
});

it("masks cached REST plugin cards in usePluginCards when plugins.cards is withdrawn while unmounted within the TTL", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  let resolveCards!: (value: pluginSettingsApi.PluginSettings[]) => void;
  const get = vi.spyOn(pluginSettingsApi, "fetchPluginSettings").mockImplementation(() => new Promise((resolve) => { resolveCards = resolve; }));
  const { Wrapper, client } = liveWrapper();
  const cachedCard: pluginSettingsApi.PluginSettings = {
    plugin: "run-analysis", title: "Cached Plugin", version: "1.0.0", description: "Cached.", launch: "everyone",
    clis: ["codex"], roles: [], agent: null, model: null, credentialId: null, agentOptions: {}, pickedModel: null, updatedAt: null,
  };
  client.setQueryData(pluginCardsKey("alice", true), [cachedCard]);
  /** Render the first visible plugin card title. */
  function PluginCardsProbe() {
    const { data } = usePluginCards(true);
    return <span data-testid="plugin-title">{data?.[0]?.title ?? "empty"}</span>;
  }
  const page = /** Toggle PluginCardsProbe mount under one ZeroReadProvider. */ (open: boolean) => <zeroReads.ZeroReadProvider>{open ? <PluginCardsProbe /> : <span>away</span>}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "plugins.cards")).toBe(true));
    act(() => {
      deliverComplete("plugins.cards", [{
        plugin: "run-analysis", launch: "everyone",
        card: {
          plugin: "run-analysis", title: "Live Plugin", version: "1.0.0", description: "Live.",
          targets: ["trial"], conversational: false, external: false, launch_levels: ["everyone", "admins", "off"],
          clis: ["codex"], sources: null, sign_ins: [], roles: [],
        },
      }], []);
      deliverComplete("plugins.picks", [], []);
      deliverComplete("plugins.settings", [], []);
      deliverComplete("plugins.roleSettings", [], []);
    });
    expect(screen.getByTestId("plugin-title")).toHaveTextContent("Live Plugin");
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    act(() => deliverComplete("plugins.cards", [], []));
    view.rerender(page(true));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1), { timeout: 250 });
    expect(screen.getByTestId("plugin-title")).toHaveTextContent("empty");
    act(() => resolveCards([{ ...cachedCard, title: "Fresh Plugin" }]));
    await waitFor(() => expect(screen.getByTestId("plugin-title")).toHaveTextContent("Fresh Plugin"));
  } finally {
    view.unmount();
    client.clear();
  }
});

it("masks cached REST run groups in useRunGroups when runGroups.forSource is withdrawn while unmounted within the TTL", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  const source = { kind: "custom", id: UUID } as const;
  const pageSpec = { limit: 50, offset: 0 };
  const groupId = "11111111-1111-4111-8111-111111111111";
  let resolveGroups!: (value: runGroupsApi.RunGroupPage) => void;
  const get = vi.spyOn(runGroupsApi, "fetchRunGroups").mockImplementation(() => new Promise((resolve) => { resolveGroups = resolve; }));
  const { Wrapper, client } = liveWrapper();
  const cachedGroup = runGroupsApi.fromStoredSummary(storedRunGroupSummary(groupId), Date.parse("2026-12-16T00:00:00Z"))!;
  client.setQueryData<runGroupsApi.RunGroupPage>(runGroupsQuery("alice", source, pageSpec).queryKey, {
    items: [cachedGroup], total: 1, limit: 50, offset: 0,
  });
  /** Render the first visible run group's id. */
  function RunGroupsProbe() {
    const { data } = useRunGroups("alice", source, pageSpec, true);
    return <span data-testid="group-id">{data ? (data.items[0]?.groupId ?? "none") : "empty"}</span>;
  }
  const page = /** Toggle RunGroupsProbe mount under one ZeroReadProvider. */ (open: boolean) => <zeroReads.ZeroReadProvider>{open ? <RunGroupsProbe /> : <span>away</span>}</zeroReads.ZeroReadProvider>;
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "runGroups.forSource")).toBe(true));
    act(() => {
      deliverComplete("runGroups.forSource", [{ groupId, summary: storedRunGroupSummary(groupId) }], []);
      deliverComplete("runGroups.idsForSource", [{ groupId }], []);
    });
    expect(screen.getByTestId("group-id")).toHaveTextContent(groupId);
    view.rerender(page(false));
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    act(() => {
      deliverComplete("runGroups.forSource", [], []);
      deliverComplete("runGroups.idsForSource", [], []);
    });
    view.rerender(page(true));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1), { timeout: 250 });
    expect(screen.getByTestId("group-id")).toHaveTextContent("empty");
    act(() => resolveGroups({ items: [], total: 0, limit: 50, offset: 0 }));
    await waitFor(() => expect(screen.getByTestId("group-id")).toHaveTextContent("none"));
  } finally {
    view.unmount();
    client.clear();
  }
});

it.each(["mounted", "remounted", "still denied"])("rechecks a recorded 403 once when Zero restores members, plugins and groups (%s)", async (mode) => {
  stubZeroToken();
  installFakeEventSource();
  const source = { kind: "custom", id: UUID } as const;
  const pageSpec = { limit: 50, offset: 0 };
  const groupId = "11111111-1111-4111-8111-111111111111";
  const denied = new api.ApiRequestError("Forbidden", 403);
  const getMembers = vi.spyOn(organizationsApi, "fetchBillingMembers")
    .mockRejectedValueOnce(denied)
    .mockResolvedValue({ members: [{ userId: "alice", displayName: "Recovered Alice", role: "owner" }], invitations: [] });
  const getPlugins = vi.spyOn(pluginSettingsApi, "fetchPluginSettings")
    .mockRejectedValueOnce(denied)
    .mockResolvedValue([{
      plugin: "run-analysis", title: "Recovered Plugin", version: "1.0.0", description: "Recovered.", launch: "everyone",
      clis: ["codex"], roles: [], agent: null, model: null, credentialId: null, agentOptions: {}, pickedModel: null, updatedAt: null,
    }]);
  const getGroups = vi.spyOn(runGroupsApi, "fetchRunGroups")
    .mockRejectedValueOnce(denied)
    .mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  const { Wrapper, client } = liveWrapper();
  if (mode === "still denied") {
    getMembers.mockRejectedValue(denied);
    getPlugins.mockRejectedValue(denied);
    getGroups.mockRejectedValue(denied);
  }
  /** Show each consumer's visible answer throughout withdrawal and recovery. */
  function RecoveryProbe() {
    const members = useBillingMembers(UUID, true);
    const plugins = usePluginCards(true);
    const groups = useRunGroups("alice", source, pageSpec, true);
    return (
      <span data-testid="recovery-state">
        {`${members.data?.members[0]?.displayName ?? "empty"}|${plugins.data?.[0]?.title ?? "empty"}|${groups.data?.items[0]?.groupId ?? "empty"}`}
      </span>
    );
  }
  const page = /** Toggle RecoveryProbe mount under one ZeroReadProvider. */ (open: boolean) => (
    <zeroReads.ZeroReadProvider>{open ? <RecoveryProbe /> : <span>away</span>}</zeroReads.ZeroReadProvider>
  );
  const view = render(page(true), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "runGroups.forSource")).toBe(true));
    /** Restore the same answers without changing any REST key. */
    const restoreRows = () => {
      deliverComplete("billingOrganizations.detail", {
        organizationId: UUID, name: "Acme", kind: "shared", createdAt: 1,
        members: [{ organizationId: UUID, userId: "alice", role: "owner", createdAt: 1, user: { displayName: "Live Alice" } }],
        invitations: [],
      }, undefined);
      deliverComplete("billingOrganizations.invitations", [], []);
      deliverComplete("plugins.cards", [{
        plugin: "run-analysis", launch: "everyone",
        card: {
          plugin: "run-analysis", title: "Live Plugin", version: "1.0.0", description: "Live.",
          targets: ["trial"], conversational: false, external: false, launch_levels: ["everyone", "admins", "off"],
          clis: ["codex"], sources: null, sign_ins: [], roles: [],
        },
      }], []);
      deliverComplete("plugins.picks", [], []);
      deliverComplete("plugins.settings", [], []);
      deliverComplete("plugins.roleSettings", [], []);
      deliverComplete("runGroups.forSource", [{ groupId, summary: storedRunGroupSummary(groupId) }], []);
      deliverComplete("runGroups.idsForSource", [{ groupId }], []);
    };
    act(restoreRows);
    expect(screen.getByTestId("recovery-state")).toHaveTextContent(`Live Alice|Live Plugin|${groupId}`);
    act(() => {
      deliverComplete("billingOrganizations.detail", undefined, undefined);
      deliverComplete("plugins.cards", [], []);
      deliverComplete("runGroups.forSource", [], []);
      deliverComplete("runGroups.idsForSource", [], []);
    });
    await waitFor(() => {
      expect(getMembers).toHaveBeenCalledTimes(1);
      expect(getPlugins).toHaveBeenCalledTimes(1);
      expect(getGroups).toHaveBeenCalledTimes(1);
      expect(isKeyAccessRefused(client, billingOrganizationKeys.members(UUID))).toBe(true);
      expect(isKeyAccessRefused(client, pluginCardsKey("alice", true))).toBe(true);
      expect(isKeyAccessRefused(client, runGroupsQuery("alice", source, pageSpec).queryKey)).toBe(true);
    });
    expect(screen.getByTestId("recovery-state")).toHaveTextContent("empty|empty|empty");
    if (mode === "remounted") view.rerender(page(false));
    act(restoreRows);
    if (mode === "remounted") view.rerender(page(true));
    expect(screen.getByTestId("recovery-state")).toHaveTextContent("empty|empty|empty");
    /** One withdrawal read and one restoration read for each key. */
    const requestCounts = () => [getMembers.mock.calls.length, getPlugins.mock.calls.length, getGroups.mock.calls.length];
    expect(requestCounts()).toEqual([2, 2, 2]);
    if (mode === "still denied") {
      await act(async () => restoreRows());
      expect(screen.getByTestId("recovery-state")).toHaveTextContent("empty|empty|empty");
      expect(requestCounts()).toEqual([2, 2, 2]);
    } else {
      await waitFor(() => expect(screen.getByTestId("recovery-state")).toHaveTextContent(`Live Alice|Live Plugin|${groupId}`), { timeout: 300 });
    }
  } finally {
    view.unmount();
    client.clear();
  }
});

it("keeps a replacement picker card delivered before withdrawal cleanup settles", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  vi.spyOn(api, "fetchAgentModels").mockImplementation(() => new Promise(() => {}));
  const { Wrapper, client } = liveWrapper();
  const key = queryKeys.agentModels("alice", "codex", "", true, UUID);
  /** Deliver a clean marker with or without the saved card. */
  const deliver = (model?: string) => deliverComplete("agentPickCards.own", [{
    userId: "alice", dirtyVersion: null,
    cards: model ? [{ userId: "alice", harness: "codex", card: savedCard(model) }] : [],
  }], []);
  const view = render(<zeroReads.ZeroReadProvider><PickerDetail /></zeroReads.ZeroReadProvider>, { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.some((v) => v.active && v.name === "agentPickCards.own")).toBe(true));
    act(() => {
      deliverComplete("agentVerdicts.list", [{ userId: "alice", dirtyVersion: null, verdicts: [] }], []);
      deliver("old-model");
    });
    await waitFor(() => expect(screen.getByTestId("picker-model")).toHaveTextContent("old-model"));
    act(() => deliver());
    expect(screen.getByTestId("picker-model")).not.toHaveTextContent("old-model");
    vi.setSystemTime(Date.now() + 1);
    act(() => deliver("new-model"));
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(client.getQueryData(key)).toMatchObject({ modelCatalog: { models: [{ providerModelId: "new-model" }] } });
    expect(screen.getByTestId("picker-model")).toHaveTextContent("new-model");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("expires display, list and leaderboard history one minute after their last reader leaves", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
  stubZeroToken();
  installFakeEventSource();
  const { Wrapper, client } = liveWrapper();
  /** Distinguish revocation from a cold empty answer in each reader. */
  function Probe() {
    const org = zeroReads.useZeroOrganizationDetail(UUID, true);
    const groups = zeroReads.useZeroRunGroupList({ kind: "custom", id: UUID }, true);
    const board = useZeroLeaderboardPage({ benchmarkId: UUID }, true);
    return <span data-testid="history">{[
      zeroReads.isZeroRevoked(org) ? "withdrawn" : org === undefined ? "cold" : "present",
      zeroReads.isZeroRevoked(groups) ? "withdrawn" : Array.isArray(groups) && !groups.length ? "cold" : "present",
      board.freshAfter > 0 ? "withdrawn" : board.coldNoRow ? "cold" : "present",
    ].join("|")}</span>;
  }
  /** Keep one client alive while two readers leave at different times. */
  const page = (count: number) => <zeroReads.ZeroReadProvider>{count > 0 && <Probe />}{count > 1 && <Probe />}</zeroReads.ZeroReadProvider>;
  const view = render(page(2), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(harness.views.filter((v) => v.active && v.name === "leaderboards.page")).toHaveLength(2));
    act(() => {
      deliverComplete("billingOrganizations.detail", { organizationId: UUID, name: "Acme", kind: "shared", createdAt: 1, members: [], invitations: [] }, undefined);
      deliverComplete("runGroups.forSource", [{ groupId: UUID, summary: storedRunGroupSummary(UUID) }], []);
      deliverComplete("runGroups.idsForSource", [{ groupId: UUID }], []);
      deliverComplete("leaderboards.page", pageRow({ benchmarkId: UUID, groupId: null, partitionId: null }), undefined);
    });
    view.rerender(page(1));
    expect(screen.getByTestId("history")).toHaveTextContent("present|present|present");
    vi.setSystemTime(Date.now() + 60_001);
    view.rerender(page(0));
    vi.setSystemTime(Date.now() + 59_999);
    deliverComplete("billingOrganizations.detail", undefined, undefined);
    deliverComplete("runGroups.forSource", [], []);
    deliverComplete("runGroups.idsForSource", [], []);
    deliverComplete("leaderboards.page", undefined, undefined);
    view.rerender(page(1));
    expect(screen.getByTestId("history")).toHaveTextContent("withdrawn|withdrawn|withdrawn");
    view.rerender(page(0));
    vi.setSystemTime(Date.now() + 60_001);
    view.rerender(page(1));
    expect(screen.getByTestId("history")).toHaveTextContent("cold|cold|cold");
  } finally {
    view.unmount();
    client.clear();
  }
});
