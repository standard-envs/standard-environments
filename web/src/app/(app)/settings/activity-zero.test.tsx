import { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { activityFromZero } from "@/data/activity-hooks";
import { apiUrl } from "@/data/test-support";
import { liveSubject } from "@/lib/live-events";
import { emitChange, installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type {
  ZeroActivityInFlightCount,
  ZeroActivityInFlightDelta,
  ZeroActivityLaunchBucket,
  ZeroPersonRow,
} from "@/lib/zero-reads";

import { Activity } from "./activity";

/** The replica's Activity slices held by each test case. */
const replica = vi.hoisted(/** Test state for mocked Zero Activity slices. */ () => ({
  inFlight: [] as ZeroActivityInFlightCount[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined,
  inFlightDeltas: [] as ZeroActivityInFlightDelta[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined,
  launches: [] as ZeroActivityLaunchBucket[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined,
  names: [] as ZeroPersonRow[] | typeof ZERO_PENDING | undefined,
}));

vi.mock("@/lib/zero-reads", /** Replace Activity and name reads beside the real module. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroActivityInFlight: /** Test replica view for folded in-flight counts. */ () => replica.inFlight,
  useZeroActivityInFlightDeltas: /** Test replica view for unfolded deltas. */ () => replica.inFlightDeltas,
  useZeroActivityLaunches: /** Test replica view for 1ms launch buckets. */ () => replica.launches,
  useZeroPersonNames: /** Test replica view for person display names. */ () => ({ rows: replica.names, held: false }),
}));

/** A fetch stub used to prove Zero reads make zero REST requests. */
function noFetch() {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** Build a replicated folded in-flight row owned by `audience:owner`. */
const countRow = (row: Omit<ZeroActivityInFlightCount, "ownerKey">): ZeroActivityInFlightCount => ({
  ...row,
  ownerKey: "audience:owner",
});

/** Build a replicated unfolded delta row owned by `audience:owner`. */
const deltaRow = (row: Omit<ZeroActivityInFlightDelta, "ownerKey">): ZeroActivityInFlightDelta => ({
  ...row,
  ownerKey: "audience:owner",
});

/** Build a replicated 1ms launch bucket owned by `audience:owner`. */
const bucketRow = (row: Omit<ZeroActivityLaunchBucket, "ownerKey">): ZeroActivityLaunchBucket => ({
  ...row,
  ownerKey: "audience:owner",
});

/** Render `<Activity />` inside its query + live-events providers. */
function open() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const renderResult = render(
    <LiveQueryProvider client={client}>
      <Activity />
    </LiveQueryProvider>,
  );
  return { ...renderResult, client };
}

beforeEach(/** Reset fake EventSource and mocked Zero slices before each test. */ () => {
  installFakeEventSource();
  replica.inFlight = [];
  replica.inFlightDeltas = [];
  replica.launches = [];
  replica.names = [];
});

afterEach(/** Restore mocks, real timers, and fetch globals after each test. */ () => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("activityFromZero", /** Unit tests for pure Zero Activity projection folding. */ () => {
  it("folds deltas over base counts, drops zeroed groups, and aggregates multi-source 1ms buckets", /** Verify in-flight deltas, distinct users, and 7d/30d cutoffs. */ () => {
    const now = new Date("2026-12-02T12:00:00.000Z").getTime();
    const day = 24 * 60 * 60 * 1000;
    const result = activityFromZero({
      now,
      days: 7,
      inFlight: [
        countRow({ sourceTable: "job_submissions", source: "jobs", name: "harbor_run", status: "running", count: 2 }),
        countRow({ sourceTable: "analyses", source: "plugins", name: "run-analysis", status: "running", count: 1 }),
      ],
      inFlightDeltas: [
        deltaRow({ deltaId: 1, sourceTable: "job_submissions", source: "jobs", name: "harbor_run", status: "running", delta: 3 }),
        deltaRow({ deltaId: 2, sourceTable: "analyses", source: "plugins", name: "run-analysis", status: "running", delta: -1 }),
        deltaRow({ deltaId: 3, sourceTable: "task_qa_sessions", source: "plugins", name: "qa-task", status: "queued", delta: 2 }),
      ],
      launches: [
        // Just inside the 7d boundary; combines analyses + task_qa_sessions for user_amy.
        bucketRow({ sourceTable: "analyses", plugin: "qa-or-analysis", userKey: "user_amy", bucketAt: now - 7 * day, userId: "user_amy", launches: 2 }),
        bucketRow({ sourceTable: "task_qa_sessions", plugin: "qa-or-analysis", userKey: "user_amy", bucketAt: now - 2 * day, userId: "user_amy", launches: 1 }),
        // Deleted account (`userId: null`) contributes launches but must NOT add to distinct users.
        bucketRow({ sourceTable: "analyses", plugin: "qa-or-analysis", userKey: "", bucketAt: now - 1000, userId: null, launches: 4 }),
        // Excluded from 7d window (1 ms older than cutoff), included in 30d window.
        bucketRow({ sourceTable: "skill2env_generations", plugin: "skill2env", userKey: "user_bob", bucketAt: now - 7 * day - 1, userId: "user_bob", launches: 5 }),
      ],
    });

    expect(result.since).toBe(new Date(now - 7 * day).toISOString());
    expect(result.inFlight).toEqual([
      { source: "jobs", name: "harbor_run", status: "running", count: 5 },
      { source: "plugins", name: "qa-task", status: "queued", count: 2 },
    ]);
    expect(result.pluginUse).toEqual([{ plugin: "qa-or-analysis", launches: 7, users: 1 }]);
    expect(result.pluginUseByUser).toEqual([
      { plugin: "qa-or-analysis", userId: null, launches: 4 },
      { plugin: "qa-or-analysis", userId: "user_amy", launches: 3 },
    ]);

    const thirtyDay = activityFromZero({
      now,
      days: 30,
      inFlight: [],
      inFlightDeltas: [],
      launches: [
        bucketRow({ sourceTable: "analyses", plugin: "qa-or-analysis", userKey: "user_amy", bucketAt: now - 7 * day, userId: "user_amy", launches: 2 }),
        bucketRow({ sourceTable: "skill2env_generations", plugin: "skill2env", userKey: "user_bob", bucketAt: now - 7 * day - 1, userId: "user_bob", launches: 5 }),
      ],
    });
    expect(thirtyDay.pluginUse).toEqual([
      { plugin: "skill2env", launches: 5, users: 1 },
      { plugin: "qa-or-analysis", launches: 2, users: 1 },
    ]);

    const unicodeOrder = activityFromZero({
      now,
      days: 7,
      inFlight: [],
      inFlightDeltas: [],
      launches: [
        // U+1F600 (supplementary) sits after U+E001 (BMP) in Python code-point order,
        // whereas UTF-16 code-unit order reverses them (0xD83D < 0xE001).
        bucketRow({ sourceTable: "analyses", plugin: "p", userKey: "u1", bucketAt: now, userId: "\u{1F600}", launches: 1 }),
        bucketRow({ sourceTable: "analyses", plugin: "p", userKey: "u2", bucketAt: now, userId: "\uE001", launches: 1 }),
      ],
    });
    expect(unicodeOrder.pluginUseByUser.map(/** Ordered user ids. */ (row) => row.userId)).toEqual(["\uE001", "\u{1F600}"]);
  });
});

describe("Activity over Zero", /** UI integration tests for `<Activity />` with Zero-first reads and timers. */ () => {
  it("mounts from Zero, folds live deltas, and switches 30d/7d with zero REST fetches", /** Render `<Activity />` from Zero, fold live updates, and toggle windows. */ async () => {
    const now = new Date("2026-12-02T12:00:00.000Z").getTime();
    vi.spyOn(Date, "now").mockReturnValue(now);
    const day = 24 * 60 * 60 * 1000;
    const fetchMock = noFetch();

    replica.inFlight = [
      countRow({ sourceTable: "job_submissions", source: "jobs", name: "harbor_run", status: "running", count: 2 }),
    ];
    replica.inFlightDeltas = [
      deltaRow({ deltaId: 10, sourceTable: "job_submissions", source: "jobs", name: "harbor_run", status: "running", delta: 1 }),
    ];
    replica.launches = [
      bucketRow({ sourceTable: "analyses", plugin: "run-analysis", userKey: "user_amy", bucketAt: now - 2 * day, userId: "user_amy", launches: 3 }),
      bucketRow({ sourceTable: "skill2env_generations", plugin: "skill2env", userKey: "user_bob", bucketAt: now - 15 * day, userId: "user_bob", launches: 2 }),
    ];
    replica.names = [
      { userId: "user_amy", displayName: "Amy", role: "contributor" },
      { userId: "user_bob", displayName: "Bob", role: "contributor" },
    ];

    const { rerender, client } = open();

    const inFlight = await screen.findByRole("table", { name: "In flight" });
    expect(within(inFlight).getByText("harbor_run").closest("tr")).toHaveTextContent("jobharbor_runrunning3");
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("run-analysis").closest("tr")).toHaveTextContent("run-analysis31");
    expect(within(plugins).getByText("skill2env").closest("tr")).toHaveTextContent("skill2env21");

    // Live delta arrives + base folds without REST fetches.
    replica.inFlight = [
      countRow({ sourceTable: "job_submissions", source: "jobs", name: "harbor_run", status: "running", count: 5 }),
    ];
    replica.inFlightDeltas = [];
    rerender(
      <LiveQueryProvider client={client}>
        <Activity />
      </LiveQueryProvider>,
    );
    expect(within(inFlight).getByText("harbor_run").closest("tr")).toHaveTextContent("running5");

    // Switching 30d -> 7d recomputes pure client fold with 0 fetches.
    const user = userEvent.setup();
    await user.selectOptions(screen.getByLabelText("Plugin launches over"), "7");
    expect(within(plugins).queryByText("skill2env")).not.toBeInTheDocument();
    expect(within(plugins).getByText("run-analysis").closest("tr")).toHaveTextContent("run-analysis31");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fires a single one-shot expiry at the nearest bucket boundary without looping", /** Verify boundary exit fires one timeout and schedules none afterward. */ () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const day = 24 * 60 * 60 * 1000;
    vi.useFakeTimers();
    vi.setSystemTime(start);
    const setTimeoutSpy = vi.spyOn(globalThis, "setTimeout");
    noFetch();

    // Expires from the 30-day window in 500 ms.
    replica.launches = [
      bucketRow({
        sourceTable: "analyses",
        plugin: "run-analysis",
        userKey: "user_amy",
        bucketAt: start - 30 * day + 500,
        userId: "user_amy",
        launches: 2,
      }),
    ];
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();
    expect(setTimeoutSpy.mock.calls.filter(/** Match boundary timer. */ ([, delay]) => delay === 501)).toHaveLength(1);

    act(/** Advance to exact last inclusive ms. */ () => {
      vi.advanceTimersByTime(500);
    });
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();

    act(/** Advance 1ms past window boundary. */ () => {
      vi.advanceTimersByTime(1);
    });
    expect(within(plugins).queryByText("run-analysis")).not.toBeInTheDocument();
    expect(within(plugins).getByText("No plugin was launched in this window.")).toBeInTheDocument();

    // Advancing further with no remaining buckets schedules zero additional timers.
    const callsAfterExpiry = setTimeoutSpy.mock.calls.length;
    act(/** Confirm no recurring timer fires while idle. */ () => {
      vi.advanceTimersByTime(60_000);
    });
    expect(setTimeoutSpy.mock.calls.length).toBe(callsAfterExpiry);

    // Changing window resets clock cleanly without relying on REST.
    fireEvent.change(screen.getByLabelText("Plugin launches over"), { target: { value: "7" } });
    expect(within(plugins).getByText("No plugin was launched in this window.")).toBeInTheDocument();
  });

  it("waits on ZERO_PENDING and falls back to REST only when Zero cannot answer", /** Verify pending replica holds off REST until disconnected. */ async () => {
    const fetchMock = vi.fn(/** Serve REST Activity fallback payload. */ async (input: string) => {
      if (input.startsWith(apiUrl("/admin/activity"))) {
        return Response.json({
          since: "2026-11-02T12:00:00Z",
          in_flight: [{ source: "jobs", name: "harbor_run", status: "running", count: 9 }],
          plugin_use: [],
          plugin_use_by_user: [],
        });
      }
      throw new Error(`unexpected ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = ZERO_PENDING;
    replica.inFlightDeltas = [];
    replica.launches = [];

    const { rerender, client } = open();
    expect(screen.getByRole("status")).toHaveTextContent("Loading…");
    expect(fetchMock).not.toHaveBeenCalled();

    // Disconnect (`undefined`) triggers REST fallback + liveSubject subscription.
    replica.inFlight = undefined;
    rerender(
      <LiveQueryProvider client={client}>
        <Activity />
      </LiveQueryProvider>,
    );

    const inFlight = await screen.findByRole("table", { name: "In flight" });
    expect(within(inFlight).getByText("harbor_run").closest("tr")).toHaveTextContent("running9");
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    await act(async () => emitChange([liveSubject.activity]));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("re-arms past MAX_TIMEOUT_MS until the full 30-day bucket boundary", /** Verify long waits split cleanly at MAX_TIMEOUT_MS without looping. */ () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    const remainingMs = thirtyDaysMs + 1 - MAX_TIMEOUT_MS;
    vi.useFakeTimers();
    vi.setSystemTime(start);
    const setTimeoutSpy = vi.spyOn(globalThis, "setTimeout");
    noFetch();

    replica.launches = [
      bucketRow({
        sourceTable: "analyses",
        plugin: "fresh-plugin",
        userKey: "user_amy",
        bucketAt: start,
        userId: "user_amy",
        launches: 1,
      }),
    ];
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("fresh-plugin")).toBeInTheDocument();
    expect(setTimeoutSpy.mock.calls.filter(/** Match clamped MAX_TIMEOUT_MS timer. */ ([, delay]) => delay === MAX_TIMEOUT_MS)).toHaveLength(1);

    act(/** Advance through clamped timeout step. */ () => {
      vi.advanceTimersByTime(MAX_TIMEOUT_MS);
    });
    // Still inside 30d window; re-arms for the remainder.
    expect(within(plugins).getByText("fresh-plugin")).toBeInTheDocument();
    expect(setTimeoutSpy.mock.calls.filter(/** Match remainder boundary timer. */ ([, delay]) => delay === remainingMs)).toHaveLength(1);

    act(/** Advance through remainder to expire bucket. */ () => {
      vi.advanceTimersByTime(remainingMs);
    });
    expect(within(plugins).queryByText("fresh-plugin")).not.toBeInTheDocument();
    const callsAfterExpiry = setTimeoutSpy.mock.calls.length;
    act(/** Confirm no further timers fire once empty. */ () => {
      vi.advanceTimersByTime(60_000);
    });
    expect(setTimeoutSpy.mock.calls.length).toBe(callsAfterExpiry);
  });

  it("expires idle REST fallback launches at oldest_launch_at and stops re-arming when null", /** Verify fallback boundary timer refetches once, re-arms from new answer, and stops when null. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    const responses = [
      {
        since: new Date(start - thirtyDaysMs).toISOString(),
        in_flight: [],
        plugin_use: [{ plugin: "run-analysis", launches: 1, users: 1 }],
        plugin_use_by_user: [{ plugin: "run-analysis", user_id: "user_amy", launches: 1 }],
        oldest_launch_at: new Date(start - thirtyDaysMs + 500).toISOString(),
      },
      {
        since: new Date(start - thirtyDaysMs + 501).toISOString(),
        in_flight: [],
        plugin_use: [{ plugin: "newer-plugin", launches: 1, users: 1 }],
        plugin_use_by_user: [{ plugin: "newer-plugin", user_id: "user_amy", launches: 1 }],
        oldest_launch_at: new Date(start - thirtyDaysMs + 5501).toISOString(),
      },
      {
        since: new Date(start - thirtyDaysMs + 5502).toISOString(),
        in_flight: [],
        plugin_use: [],
        plugin_use_by_user: [],
        oldest_launch_at: null,
      },
    ];

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const setTimeoutSpy = vi.spyOn(globalThis, "setTimeout");
    const fetchMock = vi.fn(/** Serve sequential REST fallback Activity payloads. */ async (input: string) => {
      if (input.startsWith(apiUrl("/admin/activity"))) {
        const next = responses.shift();
        if (!next) throw new Error(`unexpected extra activity fetch: ${input}`);
        return Response.json(next);
      }
      throw new Error(`unexpected ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    await act(/** Flush initial REST fetch. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // At the exact inclusive ms (`+500ms`), no refetch runs yet.
    await act(/** Advance to last inclusive ms. */ async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();

    // 1ms past the boundary fires one refetch with `since >= oldest_launch_at + 1ms` and re-arms from the new response.
    await act(/** Advance 1ms past boundary expiry. */ async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(String(fetchMock.mock.calls[1]?.[0])).toContain(
      encodeURIComponent(new Date(start - thirtyDaysMs + 501).toISOString()),
    );
    expect(within(plugins).queryByText("run-analysis")).not.toBeInTheDocument();
    expect(within(plugins).getByText("newer-plugin")).toBeInTheDocument();

    // Advance to the second bucket's boundary (`start + 5502ms`, i.e., `5001ms` later).
    await act(/** Advance to second expiry boundary. */ async () => {
      await vi.advanceTimersByTimeAsync(5001);
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(within(plugins).queryByText("newer-plugin")).not.toBeInTheDocument();
    expect(within(plugins).getByText("No plugin was launched in this window.")).toBeInTheDocument();

    // When `oldest_launch_at` is null, no further fallback timer re-arms while idle.
    const callsWhenEmpty = setTimeoutSpy.mock.calls.length;
    await act(/** Confirm idle fallback does not poll or re-arm. */ async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(setTimeoutSpy.mock.calls.length).toBe(callsWhenEmpty);
  });

  it("refetches REST fallback when a clamped timer wakes past expiry after tab suspension", /** Verify clamped MAX_TIMEOUT_MS timer checks firedAt >= nextExpiry before falling into else. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    const responses = [
      {
        since: new Date(start - thirtyDaysMs).toISOString(),
        in_flight: [],
        plugin_use: [{ plugin: "run-analysis", launches: 1, users: 1 }],
        plugin_use_by_user: [{ plugin: "run-analysis", user_id: "user_amy", launches: 1 }],
        oldest_launch_at: new Date(start).toISOString(),
      },
      {
        since: new Date(start + 1).toISOString(),
        in_flight: [],
        plugin_use: [],
        plugin_use_by_user: [],
        oldest_launch_at: null,
      },
    ];

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const fetchMock = vi.fn(/** Serve suspended-tab REST fallback payloads. */ async (input: string) => {
      if (input.startsWith(apiUrl("/admin/activity"))) {
        const next = responses.shift();
        if (!next) throw new Error(`unexpected extra activity fetch: ${input}`);
        return Response.json(next);
      }
      throw new Error(`unexpected ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    await act(/** Flush initial REST fetch. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Simulate OS/tab suspension so wall clock reaches `start + 30d + 10ms` when the clamped timer fires.
    vi.setSystemTime(start + thirtyDaysMs + 10 - MAX_TIMEOUT_MS);
    await act(/** Fire clamped MAX_TIMEOUT_MS timer after simulated suspension. */ async () => {
      await vi.advanceTimersByTimeAsync(MAX_TIMEOUT_MS);
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(within(plugins).queryByText("run-analysis")).not.toBeInTheDocument();
    expect(within(plugins).getByText("No plugin was launched in this window.")).toBeInTheDocument();
  });

  it("refetches past an expired boundary after an overlapping live-event fetch settles", /** Verify deferred live-event refetch straddling expiry still drops stale launches cleanly. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    const preBoundaryPayload = {
      since: new Date(start - thirtyDaysMs).toISOString(),
      in_flight: [],
      plugin_use: [{ plugin: "run-analysis", launches: 1, users: 1 }],
      plugin_use_by_user: [{ plugin: "run-analysis", user_id: "user_amy", launches: 1 }],
      oldest_launch_at: new Date(start - thirtyDaysMs + 500).toISOString(),
    };
    const postBoundaryPayload = {
      since: new Date(start - thirtyDaysMs + 501).toISOString(),
      in_flight: [],
      plugin_use: [],
      plugin_use_by_user: [],
      oldest_launch_at: null,
    };

    let releaseInFlight: (() => void) | undefined;
    let callCount = 0;

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const fetchMock = vi.fn(/** Hold call #2 open across the expiry boundary, then resolve pre-boundary data. */ async (input: string) => {
      if (!input.startsWith(apiUrl("/admin/activity"))) throw new Error(`unexpected ${input}`);
      callCount += 1;
      if (callCount === 1) return Response.json(preBoundaryPayload);
      if (callCount === 2) {
        await new Promise<void>(/** Hold live-event refetch pending across expiry. */ (resolve) => {
          releaseInFlight = resolve;
        });
        return Response.json(preBoundaryPayload);
      }
      if (callCount === 3) return Response.json(postBoundaryPayload);
      throw new Error(`unexpected extra activity fetch: ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    await act(/** Flush initial REST fetch. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();

    // At +250ms, a live event starts a slow REST fetch that stays in flight past the +501ms boundary.
    await act(/** Advance +250ms and emit live activity event. */ async () => {
      await vi.advanceTimersByTimeAsync(250);
      emitChange([liveSubject.activity]);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // Cross the +501ms boundary while call #2 is still pending, then resolve call #2 with pre-boundary rows.
    await act(/** Advance past boundary and settle deferred pre-boundary fetch. */ async () => {
      await vi.advanceTimersByTimeAsync(350);
      releaseInFlight?.();
      await vi.advanceTimersByTimeAsync(0);
    });

    // Without another event, the hook immediately issues the post-boundary refetch and clears the expired launch.
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(within(plugins).queryByText("run-analysis")).not.toBeInTheDocument();
    expect(within(plugins).getByText("No plugin was launched in this window.")).toBeInTheDocument();
  });

  it("recovers with failure-only backoff when the fallback boundary refetch fails", /** Verify a failed boundary refetch schedules a backoff retry that clears stale launches on recovery. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    let callCount = 0;

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const setTimeoutSpy = vi.spyOn(globalThis, "setTimeout");
    const fetchMock = vi.fn(/** Succeed initially, fail once at the boundary, then recover empty. */ async (input: string) => {
      if (!input.startsWith(apiUrl("/admin/activity"))) throw new Error(`unexpected ${input}`);
      callCount += 1;
      if (callCount === 1) {
        return Response.json({
          since: new Date(start - thirtyDaysMs).toISOString(),
          in_flight: [],
          plugin_use: [{ plugin: "run-analysis", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "run-analysis", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(start - thirtyDaysMs + 500).toISOString(),
        });
      }
      if (callCount === 2) {
        return Response.json({ detail: "temporary upstream error" }, { status: 503 });
      }
      if (callCount === 3) {
        return Response.json({
          since: new Date(start - thirtyDaysMs + 30_501).toISOString(),
          in_flight: [],
          plugin_use: [],
          plugin_use_by_user: [],
          oldest_launch_at: null,
        });
      }
      throw new Error(`unexpected extra activity fetch: ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    await act(/** Flush initial REST fetch. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();

    // Boundary refetch runs at +501ms and receives 503, leaving stale rows beside the error.
    await act(/** Advance past boundary and observe 503 failure. */ async () => {
      await vi.advanceTimersByTimeAsync(501);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();

    // Failure-only 30s backoff recovers cleanly without a live event and stops arming once null.
    await act(/** Advance through 30s failure backoff and flush recovery response. */ async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    await act(/** Flush post-response React Query observer updates. */ async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(within(plugins).queryByText("run-analysis")).not.toBeInTheDocument();
    expect(within(plugins).getByText("No plugin was launched in this window.")).toBeInTheDocument();

    const callsAfterRecovery = setTimeoutSpy.mock.calls.length;
    await act(/** Confirm no further timers fire after recovery. */ async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(setTimeoutSpy.mock.calls.length).toBe(callsAfterRecovery);
  });

  it("resets failure-only backoff back to 30s across separate recovery episodes", /** Verify consecutive failures reset on success rather than accumulating cumulatively. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    let callCount = 0;

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const fetchMock = vi.fn(/** Fail boundary 1, recover with a newer launch, then fail boundary 2. */ async (input: string) => {
      if (!input.startsWith(apiUrl("/admin/activity"))) throw new Error(`unexpected ${input}`);
      callCount += 1;
      if (callCount === 1) {
        return Response.json({
          since: new Date(start - thirtyDaysMs).toISOString(),
          in_flight: [],
          plugin_use: [{ plugin: "first-plugin", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "first-plugin", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(start - thirtyDaysMs + 500).toISOString(),
        });
      }
      if (callCount === 2) return Response.json({ detail: "err1" }, { status: 503 });
      if (callCount === 3) {
        return Response.json({
          since: new Date(start - thirtyDaysMs + 30_501).toISOString(),
          in_flight: [],
          plugin_use: [{ plugin: "second-plugin", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "second-plugin", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(start - thirtyDaysMs + 31_000).toISOString(),
        });
      }
      if (callCount === 4) return Response.json({ detail: "err2" }, { status: 503 });
      if (callCount === 5) {
        return Response.json({
          since: new Date(start - thirtyDaysMs + 61_001).toISOString(),
          in_flight: [],
          plugin_use: [],
          plugin_use_by_user: [],
          oldest_launch_at: null,
        });
      }
      throw new Error(`unexpected extra activity fetch: ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    await act(/** Flush initial REST fetch. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    // Boundary 1 fails (+501ms), recovers at +30s (at start + 30_501ms) with second-plugin.
    await act(/** Cross boundary 1 and hit err1. */ async () => {
      await vi.advanceTimersByTimeAsync(501);
    });
    await act(/** Recover episode 1 after 30s backoff. */ async () => {
      await vi.advanceTimersByTimeAsync(30_000);
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("second-plugin")).toBeInTheDocument();

    // Boundary 2 fires at start + 31_001ms (500ms later, minus the 1ms flush tick = 499ms) and fails.
    await act(/** Cross boundary 2 and hit err2. */ async () => {
      await vi.advanceTimersByTimeAsync(499);
    });
    expect(fetchMock).toHaveBeenCalledTimes(4);

    // Episode 2's first failure retries at 30_000ms (not 60_000ms cumulative).
    await act(/** Advance 30s for episode 2 recovery. */ async () => {
      await vi.advanceTimersByTimeAsync(30_000);
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetchMock).toHaveBeenCalledTimes(5);
    expect(within(plugins).queryByText("second-plugin")).not.toBeInTheDocument();
  });

  it("expires REST fallback launches at the 7-day boundary after switching windows", /** Verify switching to Last 7 days calculates fallback boundary from 7 days. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const sevenDaysMs = 7 * 24 * 60 * 60 * 1000;
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    let calls = 0;

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const fetchMock = vi.fn(/** Serve initial 30d empty response, then 7d expiring response. */ async (input: string) => {
      if (!input.startsWith(apiUrl("/admin/activity"))) throw new Error(`unexpected ${input}`);
      calls += 1;
      if (calls === 1) {
        return Response.json({
          since: new Date(start - thirtyDaysMs).toISOString(),
          in_flight: [],
          plugin_use: [],
          plugin_use_by_user: [],
          oldest_launch_at: null,
        });
      }
      if (calls === 2) {
        return Response.json({
          since: new Date(start - sevenDaysMs).toISOString(),
          in_flight: [],
          plugin_use: [{ plugin: "seven-day-plugin", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "seven-day-plugin", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(start - sevenDaysMs + 500).toISOString(),
        });
      }
      if (calls === 3) {
        return Response.json({
          since: new Date(start - sevenDaysMs + 501).toISOString(),
          in_flight: [],
          plugin_use: [],
          plugin_use_by_user: [],
          oldest_launch_at: null,
        });
      }
      throw new Error(`unexpected extra activity fetch: ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    await act(/** Flush 30d initial load. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    fireEvent.change(screen.getByLabelText("Plugin launches over"), { target: { value: "7" } });
    await act(/** Flush 7d fallback fetch. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("seven-day-plugin")).toBeInTheDocument();

    await act(/** Advance to inclusive 7d ms without refetching early. */ async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await act(/** Advance 1ms past 7d boundary. */ async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(within(plugins).queryByText("seven-day-plugin")).not.toBeInTheDocument();
  });

  it("re-arms a short fallback timer when the clock steps backward before expiry", /** Verify backward clock steps do not prematurely advance boundaryFloorRef. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    let calls = 0;

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const fetchMock = vi.fn(/** Serve initial expiring payload and empty post-boundary payload. */ async (input: string) => {
      if (!input.startsWith(apiUrl("/admin/activity"))) throw new Error(`unexpected ${input}`);
      calls += 1;
      if (calls === 1) {
        return Response.json({
          since: new Date(start - thirtyDaysMs).toISOString(),
          in_flight: [],
          plugin_use: [{ plugin: "run-analysis", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "run-analysis", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(start - thirtyDaysMs + 1000).toISOString(),
        });
      }
      if (calls === 2) {
        return Response.json({
          since: new Date(start - thirtyDaysMs + 1001).toISOString(),
          in_flight: [],
          plugin_use: [],
          plugin_use_by_user: [],
          oldest_launch_at: null,
        });
      }
      throw new Error(`unexpected extra activity fetch: ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    await act(/** Flush initial REST fetch. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();

    // Move wall clock backward by 5s so firing the 1001ms timer lands at start - 3999ms (< nextExpiry).
    vi.setSystemTime(start - 5000);
    await act(/** Fire initial short timer with wall clock behind boundary. */ async () => {
      await vi.advanceTimersByTimeAsync(1001);
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(within(plugins).getByText("run-analysis")).toBeInTheDocument();

    // Advance the remaining 5000ms to reach real wall-clock nextExpiry (`start + 1001ms`).
    await act(/** Advance remaining time past wall-clock expiry. */ async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(within(plugins).queryByText("run-analysis")).not.toBeInTheDocument();
  });

  it("isolates per-window error baselines and triggers backoff even on same-ms failure", /** Verify 7d success does not corrupt 30d error baseline and same-ms errorUpdatedAt recovers. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    const sevenDaysMs = 7 * 24 * 60 * 60 * 1000;
    let calls30 = 0;
    let calls7 = 0;

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const fetchMock = vi.fn(/** Serve 30d boundary-erroring + 7d healthy responses. */ async (input: string) => {
      if (!input.startsWith(apiUrl("/admin/activity"))) throw new Error(`unexpected ${input}`);
      const sinceIso = new URL(input, "https://test.local").searchParams.get("since") ?? "";
      const sinceMs = Date.parse(sinceIso);
      const approxSeven = Math.abs(Date.now() - sinceMs - sevenDaysMs) < 100_000;
      if (approxSeven) {
        calls7 += 1;
        return Response.json({
          since: sinceIso,
          in_flight: [],
          plugin_use: [],
          plugin_use_by_user: [],
          oldest_launch_at: null,
        });
      }
      calls30 += 1;
      if (calls30 === 1) {
        return Response.json({
          since: sinceIso,
          in_flight: [],
          plugin_use: [{ plugin: "ep1-plugin", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "ep1-plugin", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(start - thirtyDaysMs + 100).toISOString(),
        });
      }
      if (calls30 === 2) return Response.json({ detail: "err30-1" }, { status: 503 });
      if (calls30 === 3) {
        // Recover at +30_101ms with a launch expiring in +500ms; note same-ms `dataUpdatedAt` if clock unchanged.
        return Response.json({
          since: sinceIso,
          in_flight: [],
          plugin_use: [{ plugin: "ep2-plugin", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "ep2-plugin", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(Date.now() - thirtyDaysMs + 500).toISOString(),
        });
      }
      if (calls30 === 4) {
        // Switch-back read fails on 30d while cached data already expired or on boundary.
        return Response.json({
          since: sinceIso,
          in_flight: [],
          plugin_use: [{ plugin: "ep2-plugin", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "ep2-plugin", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(Date.now() - thirtyDaysMs + 200).toISOString(),
        });
      }
      if (calls30 === 5) return Response.json({ detail: "err30-2" }, { status: 503 });
      if (calls30 === 6) {
        return Response.json({
          since: sinceIso,
          in_flight: [],
          plugin_use: [],
          plugin_use_by_user: [],
          oldest_launch_at: null,
        });
      }
      throw new Error(`unexpected extra 30d call: ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    open();
    await act(/** Flush 30d initial load. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    // Trigger 30d error #1 (+101ms) and recover at +30_000ms (30d now has cumulative errorUpdateCount=1).
    await act(/** Cross boundary 1 -> 503 error. */ async () => {
      await vi.advanceTimersByTimeAsync(101);
    });
    await act(/** Recover 30d after 30s backoff. */ async () => {
      await vi.advanceTimersByTimeAsync(30_000);
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(calls30).toBe(3);

    // Switch to 7d (succeeds with 0 errors), then switch back to 30d.
    fireEvent.change(screen.getByLabelText("Plugin launches over"), { target: { value: "7" } });
    await act(/** Flush 7d load. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(calls7).toBe(1);

    fireEvent.change(screen.getByLabelText("Plugin launches over"), { target: { value: "30" } });
    await act(/** Flush 30d switch-back load. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(calls30).toBe(4);

    // Boundary 2 fires (+201ms) -> 503 error #2; if 7d clobbered 30d baseline to 0, delay would be 60s instead of 30s.
    await act(/** Cross boundary 2 -> 503 error. */ async () => {
      await vi.advanceTimersByTimeAsync(201);
    });
    expect(calls30).toBe(5);

    await act(/** Verify per-window baseline retries at 30_000ms rather than 60_000ms. */ async () => {
      await vi.advanceTimersByTimeAsync(30_000);
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(calls30).toBe(6);
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).queryByText("ep2-plugin")).not.toBeInTheDocument();
  });

  it("refetches an already-expired successful REST snapshot arriving after Zero briefly recovers", /** Verify late/reused pre-boundary REST read triggers one post-boundary replacement fetch. */ async () => {
    const start = new Date("2026-12-02T12:00:00.000Z").getTime();
    const thirtyDaysMs = 30 * 24 * 60 * 60 * 1000;
    let releaseCall1: (() => void) | undefined;
    let calls = 0;

    vi.useFakeTimers();
    vi.setSystemTime(start);
    const fetchMock = vi.fn(/** Hold call #1 open across Zero reconnect and boundary advance. */ async (input: string) => {
      if (!input.startsWith(apiUrl("/admin/activity"))) throw new Error(`unexpected ${input}`);
      calls += 1;
      if (calls === 1) {
        await new Promise<void>(/** Hold pre-boundary REST call open. */ (resolve) => {
          releaseCall1 = resolve;
        });
        return Response.json({
          since: new Date(start - thirtyDaysMs).toISOString(),
          in_flight: [],
          plugin_use: [{ plugin: "stale-late", launches: 1, users: 1 }],
          plugin_use_by_user: [{ plugin: "stale-late", user_id: "user_amy", launches: 1 }],
          oldest_launch_at: new Date(start - thirtyDaysMs + 500).toISOString(),
        });
      }
      if (calls === 2) {
        return Response.json({
          since: new Date(start - thirtyDaysMs + 600).toISOString(),
          in_flight: [],
          plugin_use: [],
          plugin_use_by_user: [],
          oldest_launch_at: null,
        });
      }
      throw new Error(`unexpected extra activity fetch: ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    replica.inFlight = undefined;
    replica.names = [{ userId: "user_amy", displayName: "Amy", role: "contributor" }];

    const { rerender, client } = open();
    await act(/** Let initial REST call #1 start while fallback is active. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Zero temporarily reconnects with a fresh launch expiring at +600ms, then drops out at +600ms.
    replica.inFlight = [];
    replica.launches = [
      bucketRow({
        sourceTable: "analyses",
        plugin: "zero-plugin",
        userKey: "user_amy",
        bucketAt: start - thirtyDaysMs + 599,
        userId: "user_amy",
        launches: 1,
      }),
    ];
    rerender(
      <LiveQueryProvider client={client}>
        <Activity />
      </LiveQueryProvider>,
    );
    await act(/** Advance +600ms so Zero boundary moves `now` to start + 600ms. */ async () => {
      await vi.advanceTimersByTimeAsync(600);
    });

    // Zero drops out again just as call #1 settles with an already-expired (+500ms) REST snapshot.
    replica.inFlight = undefined;
    rerender(
      <LiveQueryProvider client={client}>
        <Activity />
      </LiveQueryProvider>,
    );
    await act(/** Settle late pre-boundary call #1 and flush replacement read. */ async () => {
      releaseCall1?.();
      await vi.advanceTimersByTimeAsync(1);
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).queryByText("stale-late")).not.toBeInTheDocument();
    expect(within(plugins).getByText("No plugin was launched in this window.")).toBeInTheDocument();
  });
});
