import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { installFakeEventSource } from "@/lib/live-events.test-support";
import { ZeroReadProvider } from "@/lib/zero-reads";
import * as api from "./run-groups-client";
import { useRunGroups } from "./run-groups-hooks";

const BENCHMARK = "5d0c1e2f-0000-4000-8000-00000000c0de";
const SAFE = "5d0c1e2f-0000-4000-8000-000000000001";
const WITHHELD = "5d0c1e2f-0000-4000-8000-000000000002";
const WITHHELD_B = "5d0c1e2f-0000-4000-8000-000000000004";
const MISSING = "5d0c1e2f-0000-4000-8000-000000000003";
const EXTRA = "5d0c1e2f-0000-4000-8000-000000000005";
const SOURCE = { kind: "custom", id: BENCHMARK } as const;

type Listener = (rows: unknown, resultType: string) => void;
type Materialized = { name: string; listener?: Listener; destroy: ReturnType<typeof vi.fn> };

const sync = vi.hoisted(() => ({
  views: [] as Materialized[],
  connectionListeners: new Set<(state: { name: string }) => void>(),
}));

/** Extract the registered Zero query name from a `defineQueries` request object. */
function queryName(query: unknown): string {
  const q = query as { query?: { queryName?: string }; queryName?: string } | null;
  return q?.query?.queryName ?? q?.queryName ?? "";
}

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/identity")>();
  const identity = {
    userId: "viewer",
    role: "contributor" as const,
    displayName: "Viewer",
    canReview: false,
  };
  return {
    ...actual,
    useIdentity: () => ({
      identity,
      capabilities: actual.capabilitiesFor(identity),
    }),
  };
});
vi.mock("@rocicorp/zero", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@rocicorp/zero")>()),
  Zero: class {
    connection = {
      connect: vi.fn(),
      state: {
        current: { name: "connected" },
        /** Report each connection-state change until unsubscribed. */
        subscribe: (listener: (state: { name: string }) => void) => {
          sync.connectionListeners.add(listener);
          return () => { sync.connectionListeners.delete(listener); };
        },
      },
    };
    /** Record every materialized view so the test can drive each subscription independently. */
    materialize(query: unknown) {
      const destroy = vi.fn();
      const entry: Materialized = { name: queryName(query), destroy };
      sync.views.push(entry);
      return {
        addListener: (listener: Listener) => {
          entry.listener = listener;
          return vi.fn();
        },
        destroy,
      };
    }
    /** Release the fake replica. */
    close() { return Promise.resolve(); }
  },
}));

/** One stored summary matching `fromStoredSummary`, safe or scrubbed-withheld. */
function storedSummary(groupId: string, visible: boolean) {
  return {
    group_id: groupId,
    dataset_id: null,
    custom_benchmark_id: BENCHMARK,
    dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
    task_set_digest: `sha256:${"b".repeat(64)}`,
    comparison_fingerprint: null,
    selected_task_count: 1,
    total_task_count: 1,
    target_count: 1,
    n_attempts: 1,
    planned_trial_count: 1,
    submitted_by: "dev-contributor",
    created_at: "2026-11-28T00:00:00Z",
    environment: "docker",
    trial_data_visible: visible,
    targets: [{ harness: "codex", model_name: "openai/gpt-6", harness_version: "0.155.0" }],
    progress: { queued_count: 0, running_count: 0, terminal_count: 1, succeeded_count: visible ? 1 : null, failed_count: visible ? 0 : null, cancelled_count: visible ? 0 : null },
    attempts: { complete_count: visible ? 1 : null, scored_count: visible ? 1 : null, void_count: visible ? 0 : null, unscored_count: visible ? 0 : null, total_count: 1 },
    elapsed_seconds: null,
    cost_usd: null,
    stockout: null,
    has_nonterminal_child: false,
    has_analyzable_slots: false,
  };
}

/** One parsed `RunGroup` for the REST fallback answer. */
function restGroup(groupId: string, visible: boolean): api.RunGroup {
  const parsed = api.fromStoredSummary(storedSummary(groupId, visible), Date.parse("2026-11-28T00:00:00Z"));
  if (!parsed) throw new Error("invalid test summary fixture");
  return parsed;
}

/** Mount React Query + the real `ZeroReadProvider` around `useRunGroups`. */
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache and live replica context. */
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <ZeroReadProvider>{children}</ZeroReadProvider>
      </QueryClientProvider>
    );
  };
}

/** Deliver rows to every materialized view matching *name*. */
function deliver(name: string, rows: unknown[], resultType: "unknown" | "complete") {
  for (const view of sync.views) {
    if (view.name === name && view.listener) view.listener(rows, resultType);
  }
}

beforeEach(() => {
  installFakeEventSource();
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async (url: string) => (
    url === "/api/ge/sync/token" ? Response.json({ token: "sync-jwt" }) : new Response(null, { status: 204 })
  )));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  sync.views.length = 0;
  sync.connectionListeners.clear();
});

it("keeps REST on when ownForSource synced SAFE while WITHHELD is unscrubbed (Greptile P1)", /** Verify Greptile P1 keeps REST enabled while a withheld peer is unscrubbed. */ async () => {
  const restPage: api.RunGroupPage = {
    items: [restGroup(WITHHELD, false), restGroup(SAFE, true)],
    total: 2,
    limit: 50,
    offset: 0,
  };
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(restPage);
  const view = renderHook(() => useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 }), { wrapper: wrapper() });

  await waitFor(() => expect(sync.views.some((v) => v.name === "runGroups.forSource")).toBe(true));
  // Browser `runGroupSummaries` already holds SAFE (synced by `ownForSource`) while server omits unscrubbed WITHHELD.
  act(() => {
    deliver("runGroups.forSource", [{ groupId: SAFE, summary: storedSummary(SAFE, true) }], "complete");
    deliver("runGroups.idsForSource", [{ groupId: WITHHELD }, { groupId: SAFE }], "complete");
  });

  await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(view.result.current.data?.items.map((g) => g.groupId)).toEqual([WITHHELD, SAFE]));
  view.unmount();
});

it("keeps REST on when only one of two withheld peers is scrubbed", /** Verify partial scrubbing of multiple withheld peers keeps REST enabled. */ async () => {
  const restPage: api.RunGroupPage = {
    items: [restGroup(WITHHELD_B, false), restGroup(WITHHELD, false), restGroup(SAFE, true)],
    total: 3,
    limit: 50,
    offset: 0,
  };
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(restPage);
  const view = renderHook(() => useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 }), { wrapper: wrapper() });

  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => {
    deliver("runGroups.forSource", [
      { groupId: WITHHELD, summary: storedSummary(WITHHELD, false) },
      { groupId: SAFE, summary: storedSummary(SAFE, true) },
    ], "complete");
    deliver("runGroups.idsForSource", [{ groupId: WITHHELD_B }, { groupId: WITHHELD }, { groupId: SAFE }], "complete");
  });

  await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(view.result.current.data?.items.map((g) => g.groupId)).toEqual([WITHHELD_B, WITHHELD, SAFE]));
  view.unmount();
});

it("keeps REST on when a listed group has no summary row at all", /** Verify a missing summary row keeps REST enabled. */ async () => {
  const restPage: api.RunGroupPage = {
    items: [restGroup(MISSING, true), restGroup(SAFE, true)],
    total: 2,
    limit: 50,
    offset: 0,
  };
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(restPage);
  const view = renderHook(() => useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 }), { wrapper: wrapper() });

  await waitFor(() => expect(sync.views.some((v) => v.name === "runGroups.forSource")).toBe(true));
  act(() => {
    deliver("runGroups.forSource", [{ groupId: SAFE, summary: storedSummary(SAFE, true) }], "complete");
    deliver("runGroups.idsForSource", [{ groupId: MISSING }, { groupId: SAFE }], "complete");
  });

  await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(view.result.current.data?.items.map((g) => g.groupId)).toEqual([MISSING, SAFE]));
  view.unmount();
});

it("never treats the list as complete before idsForSource is server-complete, then serves scrubbed rows with REST off", /** Verify pending id list blocks completeness and complete scrubbed list turns REST off. */ async () => {
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  const view = renderHook(() => useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 }), { wrapper: wrapper() });

  await waitFor(() => expect(sync.views).toHaveLength(2));
  expect(sync.views.map((v) => v.name).sort()).toEqual(["runGroups.forSource", "runGroups.idsForSource"]);

  // Summary view arrives complete first while id list is still pending: never complete yet.
  act(() => {
    deliver("runGroups.forSource", [{ groupId: SAFE, summary: storedSummary(SAFE, true) }], "complete");
    deliver("runGroups.idsForSource", [{ groupId: SAFE }], "unknown");
  });
  expect(view.result.current.data).toBeUndefined();
  expect(fetchSpy).not.toHaveBeenCalled();

  // Scrubbed WITHHELD + SAFE both arrive and idsForSource completes: full list from Zero, REST stays off.
  act(() => {
    deliver("runGroups.forSource", [
      { groupId: WITHHELD, summary: storedSummary(WITHHELD, false) },
      { groupId: SAFE, summary: storedSummary(SAFE, true) },
    ], "complete");
    deliver("runGroups.idsForSource", [{ groupId: WITHHELD }, { groupId: SAFE }], "complete");
  });

  await waitFor(() => expect(view.result.current.data?.items.map((g) => g.groupId)).toEqual([WITHHELD, SAFE]));
  expect(fetchSpy).not.toHaveBeenCalled();
  view.unmount();
  expect(sync.views).toHaveLength(2);
  for (const child of sync.views) expect(child.destroy).toHaveBeenCalledTimes(1);
});

it("filters out an extra summary row absent from the completed id view", /** Verify summary rows not in the completed id view never enter the displayed list. */ async () => {
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  const view = renderHook(() => useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 }), { wrapper: wrapper() });

  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => {
    deliver("runGroups.forSource", [
      { groupId: EXTRA, summary: storedSummary(EXTRA, true) },
      { groupId: SAFE, summary: storedSummary(SAFE, true) },
    ], "complete");
    deliver("runGroups.idsForSource", [{ groupId: SAFE }], "complete");
  });

  await waitFor(() => expect(view.result.current.data?.items.map((g) => g.groupId)).toEqual([SAFE]));
  expect(fetchSpy).not.toHaveBeenCalled();
  view.unmount();
});

it("switches from REST fallback to Zero once a missing summary row arrives", /** Verify live recovery when a missing summary row later arrives on forSource. */ async () => {
  const restMissing = { ...restGroup(MISSING, true), environment: "gke" };
  const restPage: api.RunGroupPage = {
    items: [restMissing, restGroup(SAFE, true)],
    total: 2,
    limit: 50,
    offset: 0,
  };
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(restPage);
  const view = renderHook(/** Mount the run groups hook under test. */ () => useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 }), { wrapper: wrapper() });

  await waitFor(/** Wait for both views to open. */ () => expect(sync.views).toHaveLength(2));
  act(/** Deliver a complete id list whose MISSING summary is absent so REST answers. */ () => {
    deliver("runGroups.forSource", [{ groupId: SAFE, summary: storedSummary(SAFE, true) }], "complete");
    deliver("runGroups.idsForSource", [{ groupId: MISSING }, { groupId: SAFE }], "complete");
  });

  await waitFor(/** Confirm REST fallback served the initial list. */ () => expect(fetchSpy).toHaveBeenCalledTimes(1));
  await waitFor(/** Confirm the rendered row comes from REST. */ () => expect(view.result.current.data?.items.find(/** Match MISSING. */ (g) => g.groupId === MISSING)?.environment).toBe("gke"));

  // MISSING's summary row later arrives while idsForSource stays complete: hook switches to Zero without re-reading REST.
  act(/** Deliver MISSING's summary row on forSource. */ () => {
    deliver("runGroups.forSource", [
      { groupId: MISSING, summary: storedSummary(MISSING, true) },
      { groupId: SAFE, summary: storedSummary(SAFE, true) },
    ], "complete");
  });

  await waitFor(/** Confirm the rendered row switched to Zero's summary. */ () => expect(view.result.current.data?.items.find(/** Match MISSING. */ (g) => g.groupId === MISSING)?.environment).toBe("docker"));
  expect(view.result.current.data?.items.map(/** Extract group ids. */ (g) => g.groupId)).toEqual([MISSING, SAFE]);
  expect(fetchSpy).toHaveBeenCalledTimes(1);
  view.unmount();
});
