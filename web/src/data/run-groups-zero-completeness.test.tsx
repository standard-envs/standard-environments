import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import type { Identity } from "@/contracts";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import BenchmarkDetailPage from "@/app/(app)/benchmarks/[id]/page";
import CustomBenchmarkPage from "@/app/(app)/benchmarks/custom/[id]/page";
import { emitChange, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked, useZeroRunGroupList, ZeroReadProvider } from "@/lib/zero-reads";
import { customBenchmarkKeys, useMembersRefreshOnSettle } from "./custom-benchmarks-hooks";
import * as api from "./run-groups-client";
import { useRunGroups } from "./run-groups-hooks";
import { useAnalyzeRunOwnership } from "./analyze-run-ownership";
import { syncJwt } from "@/lib/zero-reads.test-support";

const BENCHMARK = "5d0c1e2f-0000-4000-8000-00000000c0de";
const SAFE = "5d0c1e2f-0000-4000-8000-000000000001";
const WITHHELD = "5d0c1e2f-0000-4000-8000-000000000002";
const WITHHELD_B = "5d0c1e2f-0000-4000-8000-000000000004";
const MISSING = "5d0c1e2f-0000-4000-8000-000000000003";
const EXTRA = "5d0c1e2f-0000-4000-8000-000000000005";
const SOURCE = { kind: "custom", id: BENCHMARK } as const;

type Listener = (rows: unknown, resultType: string) => void;
type Materialized = { name: string; args: unknown; listener?: Listener; destroy: ReturnType<typeof vi.fn> };

const sync = vi.hoisted(() => ({
  views: [] as Materialized[],
  connection: "connected",
  connectionListeners: new Set<(state: { name: string }) => void>(),
}));

/** Extract the registered Zero query name from a `defineQueries` request object. */
function queryName(query: unknown): string {
  const q = query as { query?: { queryName?: string }; queryName?: string } | null;
  return q?.query?.queryName ?? q?.queryName ?? "";
}

vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "viewer" } }) }));
vi.mock("@rocicorp/zero", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@rocicorp/zero")>()),
  Zero: class {
    connection = {
      connect: vi.fn(),
      state: {
        get current() { return { name: sync.connection }; },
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
      const q = query as { query?: { ast?: unknown }; ast?: unknown; customQueryID?: { args?: unknown } } | null;
      const entry: Materialized = { name: queryName(query), args: q?.customQueryID?.args ?? query, destroy };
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
      <LiveQueryProvider client={client}>
        <ZeroReadProvider>{children}</ZeroReadProvider>
      </LiveQueryProvider>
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
    url === "/api/ge/sync/token" ? Response.json({ token: syncJwt("sync-jwt", "viewer") }) : new Response(null, { status: 204 })
  )));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  sync.views.length = 0;
  sync.connection = "connected";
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

it("treats an initial complete empty idsForSource as 0 groups with 0 REST calls, even after SSE ready", /** Verify empty Zero run-group list avoids REST and ready catch-up. */ async () => {
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  const view = renderHook(/** Mount the run groups hook beside an active live stream. */ () => {
    useLiveSubjects(["other:1"], ["other"]);
    return useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 });
  }, { wrapper: wrapper() });

  await waitFor(/** Wait for both views to open. */ () => expect(sync.views).toHaveLength(2));
  act(/** Deliver complete empty views from Zero. */ () => {
    deliver("runGroups.forSource", [], "complete");
    deliver("runGroups.idsForSource", [], "complete");
  });
  await waitFor(/** Let LiveEvents open its stream. */ () => expect(streamSubjects()).toContain("other:1"));
  act(/** Deliver SSE ready on the open stream. */ () => { markReady(); });

  await waitFor(/** Confirm Zero answered an empty page. */ () => expect(view.result.current.data).toEqual({ items: [], total: 0, limit: 50, offset: 0 }));
  expect(fetchSpy).not.toHaveBeenCalled();
  expect(streamSubjects()).toEqual(["other:1"]);
  view.unmount();
});

it("treats empty after rows -> incomplete -> reconnect as withdrawn, not 0 groups", /** Verify nonempty history survives incomplete and reconnect before an empty withdrawal. */ async () => {
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [restGroup(SAFE, true)], total: 1, limit: 50, offset: 0 });
  const view = renderHook(/** Mount the run groups hook under test. */ () => useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 }), { wrapper: wrapper() });

  await waitFor(/** Wait for both views to open. */ () => expect(sync.views).toHaveLength(2));
  act(/** Deliver one group from Zero. */ () => {
    deliver("runGroups.forSource", [{ groupId: SAFE, summary: storedSummary(SAFE, true) }], "complete");
    deliver("runGroups.idsForSource", [{ groupId: SAFE }], "complete");
  });
  await waitFor(/** Confirm Zero answered SAFE. */ () => expect(view.result.current.data?.items.map((g) => g.groupId)).toEqual([SAFE]));
  expect(fetchSpy).not.toHaveBeenCalled();

  act(/** Emit an incomplete snapshot that clears rows before reconnect. */ () => {
    deliver("runGroups.forSource", [], "complete");
    deliver("runGroups.idsForSource", [{ groupId: MISSING }, { groupId: SAFE }], "complete");
  });
  await waitFor(/** Confirm REST fallback served the incomplete snapshot. */ () => expect(fetchSpy).toHaveBeenCalledTimes(1));

  act(/** Simulate Zero disconnect and reconnect so useZeroRowsAnswer recreates its effect. */ () => {
    sync.connection = "disconnected";
    for (const listener of [...sync.connectionListeners]) listener({ name: "disconnected" });
    sync.connection = "connected";
    for (const listener of [...sync.connectionListeners]) listener({ name: "connected" });
  });
  await waitFor(/** Wait for the reconnected Zero views to open. */ () => expect(sync.views).toHaveLength(4));

  act(/** Deliver an empty complete answer after reconnect, as on withdrawal. */ () => {
    deliver("runGroups.forSource", [], "complete");
    deliver("runGroups.idsForSource", [], "complete");
  });

  await waitFor(/** Confirm withdrawal triggered a fresh REST recheck instead of accepting 0 groups. */ () => expect(fetchSpy).toHaveBeenCalledTimes(2));
  view.unmount();
});

it("treats empty idsForSource with nonempty forSource as incomplete so REST answers until idsForSource catches up", /** Verify separate-poke create where forSource updates before idsForSource falls back to REST. */ async () => {
  const restSafe = { ...restGroup(SAFE, true), environment: "gke" };
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [restSafe], total: 1, limit: 50, offset: 0 });
  const view = renderHook(/** Mount the run groups hook under test. */ () => useRunGroups("viewer", SOURCE, { limit: 50, offset: 0 }), { wrapper: wrapper() });

  await waitFor(/** Wait for both views to open. */ () => expect(sync.views).toHaveLength(2));
  act(/** Deliver initial complete empty views from Zero. */ () => {
    deliver("runGroups.forSource", [], "complete");
    deliver("runGroups.idsForSource", [], "complete");
  });
  await waitFor(/** Confirm Zero answered an empty initial page with no REST. */ () => expect(view.result.current.data).toEqual({ items: [], total: 0, limit: 50, offset: 0 }));
  expect(fetchSpy).not.toHaveBeenCalled();

  // `forSource` receives the newly visible group on an earlier poke while `idsForSource` still holds `[]`.
  act(/** Deliver the new summary row ahead of its id list update. */ () => {
    deliver("runGroups.forSource", [{ groupId: SAFE, summary: storedSummary(SAFE, true) }], "complete");
  });
  await waitFor(/** Confirm REST covered the mismatch instead of holding [] as 0 groups. */ () => expect(fetchSpy).toHaveBeenCalledTimes(1));
  await waitFor(/** Confirm the rendered row comes from REST. */ () => expect(view.result.current.data?.items.find(/** Match SAFE. */ (g) => g.groupId === SAFE)?.environment).toBe("gke"));

  // `idsForSource` catches up in the next poke: switches to Zero with no further REST call.
  act(/** Deliver the matching id list update. */ () => {
    deliver("runGroups.idsForSource", [{ groupId: SAFE }], "complete");
  });
  await waitFor(/** Confirm Zero answered SAFE. */ () => expect(view.result.current.data?.items.find(/** Match SAFE. */ (g) => g.groupId === SAFE)?.environment).toBe("docker"));
  expect(fetchSpy).toHaveBeenCalledTimes(1);
  view.unmount();
});

it("keeps a withdrawn group on REST instead of withdrawn while forSource still holds a leftover row after idsForSource empties", /** Verify leftover forSource row emits incomplete rather than withdrawn until both views agree. */ async () => {
  const view = renderHook(/** Mount the Zero run-group list hook directly. */ () => useZeroRunGroupList(SOURCE, true), { wrapper: wrapper() });

  await waitFor(/** Wait for both views to open. */ () => expect(sync.views).toHaveLength(2));
  act(/** Deliver one complete group from both views. */ () => {
    deliver("runGroups.forSource", [{ groupId: SAFE, summary: storedSummary(SAFE, true) }], "complete");
    deliver("runGroups.idsForSource", [{ groupId: SAFE }], "complete");
  });
  await waitFor(/** Confirm Zero returned SAFE. */ () => expect(Array.isArray(view.result.current) && view.result.current.map(/** Extract id. */ (r) => r.groupId)).toEqual([SAFE]));

  // Withdrawal updates `idsForSource` to `[]` while `forSource` still holds the leftover row.
  act(/** Deliver empty idsForSource ahead of forSource clearing. */ () => {
    deliver("runGroups.idsForSource", [], "complete");
  });
  await waitFor(/** Confirm leftover row clears to REST fallback (undefined) without flagging withdrawn yet. */ () => expect(view.result.current).toBeUndefined());
  expect(isZeroRevoked(view.result.current)).toBe(false);

  // `forSource` catches up to `[]`: now both views agree and withdrawal fires.
  act(/** Deliver matching empty forSource. */ () => {
    deliver("runGroups.forSource", [], "complete");
  });
  await waitFor(/** Confirm withdrawn fires once both views agree on empty. */ () => expect(isZeroRevoked(view.result.current)).toBe(true));
  view.unmount();
});

it("gives the same Zero run groups for an uppercase benchmark URL id as a lowercase one", /** Verify both route pages lowercase UUIDs so case-sensitive Zero run-group views match. */ async () => {
  const fetchSpy = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  const upperBench = BENCHMARK.toUpperCase();
  const customEl = (await CustomBenchmarkPage({ params: Promise.resolve({ id: upperBench }), searchParams: Promise.resolve({}) })) as ReactElement<{ benchmarkId: string }>;
  const catalogEl = (await BenchmarkDetailPage({ params: Promise.resolve({ id: upperBench }), searchParams: Promise.resolve({}) })) as ReactElement<{ datasetId: string }>;

  const pairs: ReadonlyArray<readonly [api.BenchmarkSource, string]> = [
    [{ kind: "custom", id: customEl.props.benchmarkId }, BENCHMARK],
    [{ kind: "dataset", id: catalogEl.props.datasetId }, BENCHMARK],
  ];
  for (const [source, canonical] of pairs) {
    sync.views.length = 0;
    const view = renderHook(/** Mount useRunGroups with the route page's normalized id. */ () => useRunGroups("viewer", source, { limit: 50, offset: 0 }), { wrapper: wrapper() });
    await waitFor(/** Wait for both Zero views to materialize. */ () => expect(sync.views).toHaveLength(2));
    act(/** Deliver rows only when the Zero query received the lowercase canonical id. */ () => {
      const matched = sync.views.every((v) => JSON.stringify(v.args).includes(canonical) && !JSON.stringify(v.args).includes(upperBench));
      deliver("runGroups.forSource", matched ? [{ groupId: SAFE, summary: storedSummary(SAFE, true) }] : [], "complete");
      deliver("runGroups.idsForSource", matched ? [{ groupId: SAFE }] : [], "complete");
    });
    await waitFor(/** Confirm Zero returned SAFE without REST. */ () => expect(view.result.current.data?.items.map((g) => g.groupId)).toEqual([SAFE]));
    view.unmount();
  }
  expect(fetchSpy).not.toHaveBeenCalled();
});

const ACTIVITY = "runGroups.activityForSource";
/** One listed group as `activityForSource` delivers it, its stored row left out when *active* is undefined. */
const listed = (groupId: string, active: boolean | null | undefined, submittedBy: string | null = "peer") =>
  ({ groupId, activity: active === undefined ? undefined : { groupId, submittedBy, active } });

const VIEWER = { userId: "viewer", role: "contributor", displayName: "Viewer", canReview: false } as const;
const OWNED_PATH = "/api/ge/custom-benchmarks/5d0c1e2f-0000-4000-8000-00000000c0de/analyze/owned-run-groups";

/** Serve the token separately from the single benchmark ownership endpoint. */
function stubOwnership(answer: () => Promise<Response> | Response) {
  const ownership = vi.fn(answer);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/api/ge/sync/token") return Response.json({ token: syncJwt("sync-jwt", "viewer") });
    if (url === OWNED_PATH) return ownership();
    throw new Error("Unexpected fixture request");
  }));
  return ownership;
}

/** Mount the ownership check for *runIds* over one complete-or-pending activity view, under production's freshness window. */
async function checkOwnership(runIds: readonly string[]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const view = renderHook(() => useAnalyzeRunOwnership(VIEWER, SOURCE, new Set(runIds)), {
    wrapper: ({ children }: { children: ReactNode }) => <LiveQueryProvider client={client}><ZeroReadProvider>{children}</ZeroReadProvider></LiveQueryProvider>,
  });
  await waitFor(() => expect(sync.views.map(({ name }) => name)).toEqual([ACTIVITY]));
  /** Deliver the benchmark's listed groups and let their effects run. */
  const answer = (rows: unknown[], resultType: "unknown" | "complete" = "complete") => act(async () => { deliver(ACTIVITY, rows, resultType); });
  /** The pooled runs the viewer owns, or undefined while unknown. */
  const owned = () => view.result.current.owned && runIds.filter((id) => view.result.current.owned?.has(id));
  return { view, answer, owned };
}

it("answers Analyze ownership from the activity rows, with no summary synced and no request", async () => {
  const request = stubOwnership(() => Response.json([]));
  const { view, answer, owned } = await checkOwnership([SAFE, WITHHELD, EXTRA]);
  await answer([listed(SAFE, false, "viewer"), listed(WITHHELD, null, "viewer")], "unknown");
  expect(owned()).toBeUndefined();
  await answer([listed(SAFE, false, "viewer"), listed(WITHHELD, null, "viewer"), listed(EXTRA, false, "foreign-user")]);
  expect(owned()).toEqual([SAFE, WITHHELD]);
  expect(view.result.current.refresh).toBeUndefined();
  expect(request).not.toHaveBeenCalled();
  expect(sync.views.map(({ name }) => name)).toEqual([ACTIVITY]);
});

it.each([
  ["has no known submitter", [listed(MISSING, false, null)]],
  ["has no stored row", [listed(MISSING, undefined)]],
  ["is not listed", []],
])("asks REST once for Analyze ownership when a pooled run %s", async (_, missing) => {
  const request = stubOwnership(() => Response.json([MISSING]));
  const { view, answer, owned } = await checkOwnership([SAFE, MISSING]);
  const foreign = listed(SAFE, false, "foreign-user");
  await answer([foreign, ...missing], "unknown");
  expect(owned()).toBeUndefined();
  expect(request).not.toHaveBeenCalled();

  await answer([foreign, ...missing]);
  await waitFor(() => expect(owned()).toEqual([MISSING]));
  expect(request).toHaveBeenCalledTimes(1);

  await answer([foreign, listed(MISSING, false, "viewer")]);
  await waitFor(() => expect(view.result.current.refresh).toBeUndefined());
  expect(owned()).toEqual([MISSING]);
  expect(request).toHaveBeenCalledTimes(1);
});

it("asks REST again, each time, when a run it had answered for leaves a list that keeps others", async () => {
  const request = stubOwnership(() => Response.json([SAFE]));
  const { answer, owned } = await checkOwnership([SAFE]);
  const both = [listed(SAFE, false, "viewer"), listed(EXTRA, false, "viewer")];
  await answer([listed(SAFE, undefined), listed(EXTRA, false, "viewer")]);
  await waitFor(() => expect(owned()).toEqual([SAFE]));

  for (const reads of [2, 3]) {
    await answer(both);
    expect(owned()).toEqual([SAFE]);
    const recheck = Promise.withResolvers<Response>();
    request.mockImplementationOnce(() => recheck.promise);
    await answer([listed(EXTRA, false, "viewer")]);
    expect(owned()).toBeUndefined();
    await waitFor(() => expect(request).toHaveBeenCalledTimes(reads));
    await act(async () => { recheck.resolve(Response.json([])); });
    await waitFor(() => expect(owned()).toEqual([]));
  }
});

it("drops a REST ownership answer that lands after Zero has answered", async () => {
  const late = Promise.withResolvers<Response>();
  const request = stubOwnership(() => Response.json([]));
  request.mockImplementationOnce(() => late.promise);
  const { answer, owned } = await checkOwnership([SAFE]);
  await answer([listed(SAFE, undefined)]);
  await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
  await answer([listed(SAFE, false, "foreign-user")]);
  await act(async () => { late.resolve(Response.json([SAFE])); });
  expect(owned()).toEqual([]);
  await answer([listed(EXTRA, false, "viewer")]);
  await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(owned()).toEqual([]));
});

it("keeps Analyze ownership through a reconnect without a request", async () => {
  const request = stubOwnership(() => Response.json([]));
  const { answer, owned } = await checkOwnership([SAFE]);
  await answer([listed(SAFE, false, "viewer")]);
  for (const name of ["disconnected", "connected"]) {
    await act(async () => { sync.connection = name; for (const listener of sync.connectionListeners) listener({ name }); });
    expect(owned()).toEqual([SAFE]);
  }
  await waitFor(() => expect(sync.views).toHaveLength(2));
  await answer([], "unknown");
  expect(owned()).toEqual([SAFE]);
  expect(request).not.toHaveBeenCalled();
});

/** Losing a complete replica answer clears an earlier REST grant before reauthorization. */
it("clears cached ownership when the source rows are revoked", async () => {
  const refusal = Promise.withResolvers<Response>();
  const request = stubOwnership(() => refusal.promise);
  request.mockImplementationOnce(() => Response.json([SAFE]));
  const { view, answer, owned } = await checkOwnership([SAFE]);
  await answer([listed(SAFE, undefined)]);
  await waitFor(() => expect(owned()).toEqual([SAFE]));

  await answer([listed(SAFE, false, "viewer")]);
  await waitFor(() => expect(view.result.current.refresh).toBeUndefined());
  expect(owned()).toEqual([SAFE]);

  await answer([]);
  expect(owned()).toBeUndefined();
  await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  await act(async () => { refusal.resolve(Response.json({ detail: "Benchmark read refused" }, { status: 404 })); });
  await waitFor(() => expect(view.result.current.error?.message).toBe("Benchmark read refused"));
  expect(owned()).toBeUndefined();

  await answer([listed(SAFE, false, "viewer")]);
  expect(owned()).toBeUndefined();
  expect(view.result.current.error?.message).toBe("Benchmark read refused");
  expect(request).toHaveBeenCalledTimes(2);
});

/** A new viewer, role, or benchmark starts with no ownership from the earlier cache. */
it("scopes fallback ownership to the viewer, role and benchmark", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  const request = vi.fn<(url: string) => Promise<Response>>(async () => Response.json([SAFE]));
  vi.stubGlobal("fetch", request);
  const second = { kind: "custom", id: "5d0c1e2f-0000-4000-8000-00000000beef" } as const;
  const initialProps: { viewer: Identity; source: api.BenchmarkSource } = { viewer: VIEWER, source: SOURCE };
  const view = renderHook(
    ({ viewer, source }) => useAnalyzeRunOwnership(viewer, source, new Set([SAFE])),
    { initialProps, wrapper: wrapper() },
  );

  await waitFor(() => expect(view.result.current.owned?.has(SAFE)).toBe(true));
  request.mockImplementation(async () => Response.json([]));

  for (const next of [
    { viewer: { ...VIEWER, role: "lab" as const }, source: SOURCE },
    { viewer: { ...VIEWER, userId: "another-viewer" }, source: SOURCE },
    { viewer: VIEWER, source: second },
  ]) {
    view.rerender(next);
    expect(view.result.current.owned?.has(SAFE)).not.toBe(true);
    await waitFor(() => expect(view.result.current.owned?.has(SAFE)).toBe(false));
  }
  expect(request.mock.calls.map(([url]) => url)).toEqual([
    OWNED_PATH, OWNED_PATH, OWNED_PATH, "/api/ge/custom-benchmarks/5d0c1e2f-0000-4000-8000-00000000beef/analyze/owned-run-groups",
  ]);
});

it("gives two run-group withdrawals in one millisecond distinct markers", async () => {
  vi.spyOn(Date, "now").mockReturnValue(1_800_000_000_000);
  const view = renderHook(() => useZeroRunGroupList(SOURCE, true), { wrapper: wrapper() });
  await waitFor(() => expect(sync.views).toHaveLength(2));
  const rows = [{ groupId: SAFE, summary: storedSummary(SAFE, true) }];
  const ids = [{ groupId: SAFE }];
  act(() => {
    deliver("runGroups.forSource", rows, "complete");
    deliver("runGroups.idsForSource", ids, "complete");
  });
  await waitFor(() => expect(Array.isArray(view.result.current)).toBe(true));
  act(() => {
    deliver("runGroups.forSource", [], "complete");
    deliver("runGroups.idsForSource", [], "complete");
  });
  await waitFor(() => expect(isZeroRevoked(view.result.current)).toBe(true));
  const first = (view.result.current as { zeroReadRevokedAt: number }).zeroReadRevokedAt;
  act(() => {
    deliver("runGroups.forSource", rows, "complete");
    deliver("runGroups.idsForSource", ids, "complete");
  });
  await waitFor(() => expect(Array.isArray(view.result.current)).toBe(true));
  act(() => {
    deliver("runGroups.forSource", [], "complete");
    deliver("runGroups.idsForSource", [], "complete");
  });
  await waitFor(() => expect(isZeroRevoked(view.result.current)).toBe(true));
  const second = (view.result.current as { zeroReadRevokedAt: number }).zeroReadRevokedAt;
  expect(second).toBe(first + 1);
  view.unmount();
});

it("does not show a source's old rows after a silent second source and return", async () => {
  const other: api.BenchmarkSource = { kind: "custom", id: "5d0c1e2f-0000-4000-8000-0000000000aa" };
  const initialProps: { source: api.BenchmarkSource } = { source: SOURCE };
  const view = renderHook(
    /** Mount the direct Zero run group list for the current source. */
    ({ source }) => useZeroRunGroupList(source, true),
    { wrapper: wrapper(), initialProps },
  );
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => {
    deliver("runGroups.forSource", [{ groupId: SAFE, summary: storedSummary(SAFE, true) }], "complete");
    deliver("runGroups.idsForSource", [{ groupId: SAFE }], "complete");
  });
  await waitFor(() => expect(Array.isArray(view.result.current) && view.result.current.map((row) => row.groupId)).toEqual([SAFE]));
  view.rerender({ source: other });
  await waitFor(() => expect(sync.views).toHaveLength(4));
  expect(view.result.current).toBe(ZERO_PENDING);
  view.rerender({ source: SOURCE });
  await waitFor(() => expect(sync.views).toHaveLength(6));
  expect(view.result.current).toBe(ZERO_PENDING);
});

const SCOPES = [
  { queryKey: customBenchmarkKeys.leaderboard("viewer", BENCHMARK) },
  { queryKey: customBenchmarkKeys.members("viewer", BENCHMARK), exact: true },
  { queryKey: customBenchmarkKeys.rounds("viewer", BENCHMARK), exact: true },
];

/** The id of the *n*th listed group. */
const nth = (n: number) => `5d0c1e2f-0000-4000-8000-${String(n).padStart(12, "0")}`;
/** Mount the settle watcher over the real Zero provider, counting its refreshes and every group request. */
async function watchSettles() {
  // Production's freshness window (`createQueryClient`), so an old cached answer is there to be mistaken for a new one.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const calls: string[] = [];
  const cancel = client.cancelQueries.bind(client), invalidate = client.invalidateQueries.bind(client);
  vi.spyOn(client, "cancelQueries").mockImplementation((filters, options) => { calls.push(`cancel ${JSON.stringify(filters)}`); return cancel(filters, options); });
  vi.spyOn(client, "invalidateQueries").mockImplementation((filters, options) => { calls.push(`invalidate ${JSON.stringify(filters)}`); return invalidate(filters, options); });
  const list = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  const detail = vi.spyOn(api, "fetchRunGroup").mockRejectedValue(new Error("no detail read expected"));
  const view = renderHook(() => useMembersRefreshOnSettle("viewer", SOURCE, BENCHMARK), {
    wrapper: ({ children }: { children: ReactNode }) => <LiveQueryProvider client={client}><ZeroReadProvider>{children}</ZeroReadProvider></LiveQueryProvider>,
  });
  await waitFor(() => expect(sync.views.map(({ name }) => name)).toEqual([ACTIVITY]));
  /** Full refreshes so far, each scope cancelled before it is invalidated. */
  const refreshes = () => {
    const scoped = calls.filter((call) => SCOPES.some((scope) => call.endsWith(JSON.stringify(scope))));
    const count = scoped.length / 6;
    for (const scope of SCOPES.map((filters) => JSON.stringify(filters))) {
      expect(scoped.filter((call) => call.endsWith(scope)).map((call) => call.split(" ")[0])).toEqual(Array.from({ length: count }, () => ["cancel", "invalidate"]).flat());
    }
    return count;
  };
  /** Deliver one complete list of groups and let its effects run. */
  const answer = (rows: unknown[]) => act(async () => { deliver(ACTIVITY, rows, "complete"); });
  return { view, client, list, detail, refreshes, answer };
}

it("refreshes when the 255th group settles, and again after it resumes, with no summary or group request", async () => {
  const { list, detail, refreshes, answer } = await watchSettles();
  const older = Array.from({ length: 254 }, (_, index) => listed(nth(index), false));
  await answer([...older, listed(nth(255), true)]);
  expect(refreshes()).toBe(0);
  await answer([...older, listed(nth(255), false)]);
  expect(refreshes()).toBe(1);
  await answer([...older, listed(nth(255), false)]);
  expect(refreshes()).toBe(1);
  await answer([...older, listed(nth(255), true)]);
  await answer([...older, listed(nth(255), false)]);
  expect(refreshes()).toBe(2);
  expect(sync.views.map(({ name }) => name)).toEqual([ACTIVITY]);
  expect(list).not.toHaveBeenCalled();
  expect(detail).not.toHaveBeenCalled();
});

it("refreshes once for a batch of groups first seen finished after the page opened", async () => {
  const { refreshes, answer } = await watchSettles();
  await answer([]);
  await answer([listed(nth(1), false), listed(nth(2), false), listed(nth(3), true)]);
  expect(refreshes()).toBe(1);
});

it("keeps what it knew of a group through an unknown answer, and never asks for another person's", async () => {
  const { list, refreshes, answer } = await watchSettles();
  await answer([listed(nth(1), true), listed(nth(2), null), listed(nth(3), false)]);
  await answer([listed(nth(1), null), listed(nth(2), false), listed(nth(3), null)]);
  await answer([listed(nth(1), null), listed(nth(2), false), listed(nth(3), false)]);
  expect(refreshes()).toBe(0);
  await answer([listed(nth(1), false), listed(nth(2), false), listed(nth(3), false)]);
  expect(refreshes()).toBe(1);
  await answer([listed(nth(1), false), listed(nth(2), false), listed(nth(3), false), listed(nth(4), null)]);
  expect(refreshes()).toBe(1);
  expect(list).not.toHaveBeenCalled();
});

it("reads the viewer's own withheld groups by id, and refreshes as one settles", async () => {
  const { list, refreshes, answer } = await watchSettles();
  const running = { ...restGroup(WITHHELD, true), submittedBy: "viewer", progress: { ...restGroup(WITHHELD, true).progress, runningCount: 1 } };
  list.mockResolvedValue({ items: [running], total: 1, limit: 50, offset: 0 });
  await answer([listed(WITHHELD, null, "viewer"), listed(WITHHELD_B, null), listed(SAFE, false, "viewer")]);
  await waitFor(() => expect(streamSubjects()).toEqual([`run_group:${WITHHELD}`]));
  await act(async () => { markReady(); });
  await waitFor(() => expect(list).toHaveBeenCalledTimes(1));
  expect(list.mock.calls[0].slice(0, 2)).toEqual([SOURCE, { limit: 50, groupIds: [WITHHELD] }]);
  expect(refreshes()).toBe(0);
  list.mockResolvedValue({ items: [restGroup(WITHHELD, true)], total: 1, limit: 50, offset: 0 });
  await act(async () => { emitChange([`run_group:${WITHHELD}`]); });
  await waitFor(() => expect(refreshes()).toBe(1));
});

it("reads every one of 51 withheld groups that are the viewer's or have no stored submitter", async () => {
  const { list, answer } = await watchSettles();
  const ids = Array.from({ length: 51 }, (_, index) => nth(index));
  await answer([listed(nth(60), null), ...ids.map((id, index) => listed(id, null, index === 7 ? null : "viewer"))]);
  await waitFor(() => expect(streamSubjects()).toHaveLength(51));
  await act(async () => { markReady(); });
  await waitFor(() => expect(list.mock.calls.flatMap(([, page]) => page?.groupIds ?? [])).toEqual(ids));
});

it("reads REST while a listed group has no stored row, following one off the page, then stops once Zero answers", async () => {
  const { list, detail, refreshes, answer } = await watchSettles();
  await answer([listed(nth(1), true), listed(nth(2), false)]);
  list.mockResolvedValue({ items: [restGroup(nth(2), true)], total: 2, limit: 50, offset: 0 });
  detail.mockResolvedValue({ ...restGroup(nth(1), true), progress: { ...restGroup(nth(1), true).progress, runningCount: 1 } });
  await answer([listed(nth(1), true), listed(nth(2), false), listed(nth(3), undefined)]);
  await waitFor(() => expect(detail).toHaveBeenCalledTimes(1));
  expect(list.mock.calls[0].slice(0, 2)).toEqual([SOURCE, { limit: 50, offset: 0 }]);
  await waitFor(() => expect(streamSubjects()).toContain(`run_group:${nth(1)}`));
  expect(refreshes()).toBe(0);
  detail.mockResolvedValue(restGroup(nth(1), true));
  await act(async () => { emitChange([`run_group:${nth(1)}`]); });
  await waitFor(() => expect(refreshes()).toBe(1));

  await answer([listed(nth(1), false), listed(nth(2), false), listed(nth(3), true)]);
  expect(refreshes()).toBe(1);
  await waitFor(() => expect(streamSubjects()).toEqual([]));
  expect(sync.views.map(({ name }) => name)).toEqual([ACTIVITY]);
});

it("forgets a group that leaves the list, and counts one that comes back finished as new", async () => {
  const { detail, refreshes, answer } = await watchSettles();
  await answer([listed(nth(1), false), listed(nth(2), true), listed(nth(3), false)]);
  await answer([listed(nth(3), false)]);
  expect(refreshes()).toBe(0);
  expect(detail).not.toHaveBeenCalled();
  await answer([listed(nth(1), false), listed(nth(3), false)]);
  expect(refreshes()).toBe(1);
});

it("does not take a settled group for running from an old REST page while a new one is on its way", async () => {
  const { list, refreshes, answer } = await watchSettles();
  const running = { ...restGroup(nth(1), true), progress: { ...restGroup(nth(1), true).progress, runningCount: 1 } };
  list.mockResolvedValue({ items: [running], total: 1, limit: 50, offset: 0 });
  await answer([listed(nth(1), undefined)]);
  await waitFor(() => expect(streamSubjects()).toContain(`run_group:${nth(1)}`));
  await answer([listed(nth(1), true)]);
  await answer([listed(nth(1), false)]);
  expect(refreshes()).toBe(1);
  const fresh = Promise.withResolvers<api.RunGroupPage>();
  list.mockReturnValue(fresh.promise);
  await answer([listed(nth(1), false), listed(nth(2), undefined)]);
  await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
  await act(async () => { fresh.resolve({ items: [restGroup(nth(1), true)], total: 1, limit: 50, offset: 0 }); });
  await waitFor(() => expect(streamSubjects()).toEqual(["user_runs:viewer"]));
  expect(refreshes()).toBe(1);
});

/** One REST answer for *groupId* with *runningCount* tasks at work. */
const working = (groupId: string, runningCount: number): api.RunGroup =>
  ({ ...restGroup(groupId, true), progress: { ...restGroup(groupId, true).progress, runningCount } });

it("waits for a new answer when the viewer's withheld groups are ones it has read before", async () => {
  const { list, refreshes, answer } = await watchSettles();
  list.mockResolvedValue({ items: [working(WITHHELD, 0)], total: 1, limit: 50, offset: 0 });
  await answer([listed(WITHHELD, null, "viewer")]);
  await waitFor(() => expect(streamSubjects()).toEqual([`run_group:${WITHHELD}`]));
  await act(async () => { markReady(); });
  await waitFor(() => expect(list).toHaveBeenCalledTimes(1));
  list.mockResolvedValue({ items: [working(WITHHELD, 1), working(WITHHELD_B, 1)], total: 2, limit: 50, offset: 0 });
  await answer([listed(WITHHELD, null, "viewer"), listed(WITHHELD_B, null, "viewer")]);
  await waitFor(() => expect(streamSubjects()).toEqual([`run_group:${WITHHELD}`, `run_group:${WITHHELD_B}`]));
  await act(async () => { markReady(); });
  await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
  const fresh = Promise.withResolvers<api.RunGroupPage>();
  list.mockReturnValue(fresh.promise);
  await answer([listed(WITHHELD, null, "viewer"), listed(WITHHELD_B, true, "viewer")]);
  expect(refreshes()).toBe(0);
  await act(async () => { fresh.resolve({ items: [working(WITHHELD, 0)], total: 1, limit: 50, offset: 0 }); });
  await waitFor(() => expect(refreshes()).toBe(1));
});

it("follows a group off the page by a new read, not by the detail another view left cached", async () => {
  const { client, list, detail, refreshes, answer } = await watchSettles();
  client.setQueryData(["run-group", "viewer", nth(1)], working(nth(1), 0));
  await answer([listed(nth(1), true)]);
  list.mockResolvedValue({ items: [], total: 1, limit: 50, offset: 0 });
  const fresh = Promise.withResolvers<api.RunGroup>();
  detail.mockReturnValue(fresh.promise);
  await answer([listed(nth(1), true), listed(nth(2), undefined)]);
  await waitFor(() => expect(detail).toHaveBeenCalled());
  expect(refreshes()).toBe(0);
  await act(async () => { fresh.resolve(working(nth(1), 0)); });
  await waitFor(() => expect(refreshes()).toBe(1));
});

it.each([
  ["withheld", () => Promise.resolve(restGroup(nth(1), false))],
  ["refused", () => Promise.reject(Object.assign(new Error("not found"), { status: 404 }))],
])("stops following a group whose detail is %s, and counts it as new when it comes back finished", async (_, read) => {
  const { list, detail, refreshes, answer } = await watchSettles();
  await answer([listed(nth(1), true)]);
  list.mockResolvedValue({ items: [], total: 1, limit: 50, offset: 0 });
  detail.mockImplementation(read);
  await answer([listed(nth(1), true), listed(nth(2), undefined)]);
  await waitFor(() => expect(detail).toHaveBeenCalled());
  await waitFor(() => expect(streamSubjects()).toEqual(["user_runs:viewer"]));
  expect(refreshes()).toBe(0);
  await answer([listed(nth(1), false), listed(nth(2), true)]);
  expect(refreshes()).toBe(1);
});

it("keeps what it knew when the whole list is withdrawn, and refreshes on what REST shows settled", async () => {
  const { list, refreshes, answer } = await watchSettles();
  await answer([listed(nth(1), true), listed(nth(2), false)]);
  list.mockResolvedValue({ items: [working(nth(1), 0), working(nth(2), 1)], total: 2, limit: 50, offset: 0 });
  await answer([]);
  await waitFor(() => expect(streamSubjects()).toContain(`run_group:${nth(2)}`));
  await waitFor(() => expect(refreshes()).toBe(1));
  list.mockResolvedValue({ items: [working(nth(1), 0), working(nth(2), 0)], total: 2, limit: 50, offset: 0 });
  await act(async () => { emitChange([`run_group:${nth(2)}`]); });
  await waitFor(() => expect(refreshes()).toBe(2));
});

it("follows a group only Zero had listed once the whole list is withdrawn", async () => {
  const { list, detail, refreshes, answer } = await watchSettles();
  await answer([listed(nth(1), true), listed(nth(2), false)]);
  list.mockResolvedValue({ items: [working(nth(2), 0)], total: 2, limit: 50, offset: 0 });
  detail.mockResolvedValue(working(nth(1), 1));
  await answer([]);
  await waitFor(() => expect(streamSubjects()).toContain(`run_group:${nth(1)}`));
  expect(refreshes()).toBe(0);
  detail.mockResolvedValue(working(nth(1), 0));
  await act(async () => { emitChange([`run_group:${nth(1)}`]); });
  await waitFor(() => expect(refreshes()).toBe(1));
});

it("reads only the followed group that changed", async () => {
  const { list, detail, refreshes, answer } = await watchSettles();
  await answer([listed(nth(1), true), listed(nth(2), true), listed(nth(3), true)]);
  list.mockResolvedValue({ items: [], total: 3, limit: 50, offset: 0 });
  const settled = new Set<string>();
  detail.mockImplementation((groupId) => Promise.resolve(working(groupId, settled.has(groupId) ? 0 : 1)));
  await answer([]);
  await waitFor(() => expect(streamSubjects()).toEqual([nth(1), nth(2), nth(3)].map((id) => `run_group:${id}`).concat("user_runs:viewer")));
  await waitFor(() => expect(new Set(detail.mock.calls.map(([groupId]) => groupId)).size).toBe(3));
  detail.mockClear();
  settled.add(nth(2));
  await act(async () => { emitChange([`run_group:${nth(2)}`]); });
  await waitFor(() => expect(refreshes()).toBe(1));
  expect(detail.mock.calls.map(([groupId]) => groupId)).toEqual([nth(2)]);
});

/** Follow the first group off REST's page, then withdraw the whole list while REST's next page is held back. */
async function withdrawWhileFollowed() {
  const watcher = await watchSettles();
  const { list, detail, answer } = watcher;
  await answer([listed(nth(1), true), listed(nth(2), false)]);
  list.mockResolvedValue({ items: [working(nth(2), 0)], total: 2, limit: 50, offset: 0 });
  detail.mockResolvedValue(working(nth(1), 1));
  await answer([listed(nth(1), true), listed(nth(2), false), listed(nth(3), undefined)]);
  await waitFor(() => expect(streamSubjects()).toContain(`run_group:${nth(1)}`));
  const page = Promise.withResolvers<api.RunGroupPage>();
  list.mockClear();
  list.mockReturnValue(page.promise);
  await answer([]);
  await waitFor(() => expect(list).toHaveBeenCalled());
  return { ...watcher, page };
}

it.each(["before", "after"])("refreshes once for a followed group that settles %s REST answers a withdrawn list", async (when) => {
  const { detail, refreshes, page } = await withdrawWhileFollowed();
  /** Let REST's page land, without the followed group. */
  const land = () => act(async () => { page.resolve({ items: [working(nth(2), 0)], total: 2, limit: 50, offset: 0 }); });
  if (when === "after") await land();
  expect(refreshes()).toBe(0);
  detail.mockResolvedValue(working(nth(1), 0));
  await act(async () => { emitChange([`run_group:${nth(1)}`]); });
  await waitFor(() => expect(refreshes()).toBe(1));
  if (when === "before") await land();
  await waitFor(() => expect(streamSubjects()).toEqual(["user_runs:viewer"]));
  expect(refreshes()).toBe(1);
});

it.each([403, 404])("stops following, with no refresh, when REST refuses a withdrawn list and its group with %i", async (status) => {
  const { detail, refreshes, page } = await withdrawWhileFollowed();
  const refused = Object.assign(new Error("refused"), { status });
  detail.mockReset().mockRejectedValue(refused);
  await act(async () => { page.reject(refused); emitChange([`run_group:${nth(1)}`]); });
  await waitFor(() => expect(detail).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(streamSubjects()).not.toContain(`run_group:${nth(1)}`));
  await act(async () => { emitChange([`run_group:${nth(1)}`]); });
  expect(detail).toHaveBeenCalledTimes(1);
  expect(refreshes()).toBe(0);
});
