import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { AnalyzeIssues } from "@/components/analyze-issues";
import { useLeaderboardComparison } from "@/components/leaderboard-group-bar";
import { ModelGroupsLeaderboard } from "@/components/leaderboard-model-groups";
import {
  ID as MODEL_BENCHMARK_ID,
  SETUP as MODEL_SETUP_ID,
  page as modelGroupPageFixture,
  saved as savedModelGroup,
  settings as modelGroupSettingsFixture,
} from "@/components/leaderboard-model-groups.test-support";
import standardPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import standardGroups from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import { CustomBenchmarkRequestError } from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import { IdentityProvider } from "@/lib/identity";
import { LiveEventsProvider } from "@/lib/live-events";
import { installFakeEventSource } from "@/lib/live-events.test-support";
import { maskedPageReadResult } from "@/lib/zero-leaderboard-page";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import {
  getQueryRefusalTimestamp,
  isQueryAccessRefused,
  isQueryScopeAccessRefused,
  maskRefusedQueryResult,
  observeQueryCacheRefusals,
  useObserveQueryRefusals,
  useQueryScopeAccessRefused,
} from "@/lib/zero-revocation-gate";

const ports = vi.hoisted(/** Provide mutable Zero replica port for leaderboard recovery tests. */ () => ({
  replica: undefined as unknown,
}));

vi.mock("next/navigation", /** Stub navigation hooks for leaderboard comparison tests. */ () => ({
  useSearchParams: /** Return empty search params. */ () => new URLSearchParams(),
  useRouter: /** Return no-op router replace. */ () => ({ replace: /** No-op URL replace. */ () => {} }),
}));

vi.mock("@/lib/zero-reads", /** Supply test Zero replica for leaderboard page subscriptions. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...actual,
    useZeroReadClient: /** Return test Zero replica when configured. */ () => ports.replica,
    zeroReadQueries: {
      ...actual.zeroReadQueries,
      leaderboards: {
        ...actual.zeroReadQueries.leaderboards,
        page: /** Forward page selection args directly to test replica. */ (args: unknown) => args,
      },
    },
  };
});

const BENCHMARK_ID = "11111111-1111-4111-8111-111111111111";
const VIEWER = "alice";
const IDENTITY = { userId: VIEWER, role: "contributor" as const, displayName: "Alice", canReview: false };

/** Return a JSON Response with the given status. */
function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

beforeEach(/** Reset mocks and Zero replica port before each test. */ () => {
  ports.replica = undefined;
  vi.restoreAllMocks();
});

afterEach(/** Clean up DOM and stubbed globals after each test. */ () => {
  cleanup();
  vi.unstubAllGlobals();
});

it("ignores manual setQueryData writes when clearing a refused query or recovering a refused scope", /** Local setQueryData cannot clear a 403 refusal marker or reopen a refused scope; only a real fetchQuery does. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const stop = observeQueryCacheRefusals(client);
  try {
    const scopePrefix = ["manual-write-scope", VIEWER] as const;
    const keyA = [...scopePrefix, "a"] as const;
    const keyB = [...scopePrefix, "b"] as const;

    await client.fetchQuery({ queryKey: keyA, queryFn: /** Load initial authorized page A. */ async () => ({ rows: ["a"] }) });
    await expect(
      client.fetchQuery({
        queryKey: keyB,
        queryFn: /** Refuse page B with 403. */ async () => {
          throw new CustomBenchmarkRequestError("Forbidden", 403);
        },
      }),
    ).rejects.toThrow("Forbidden");

    const queryB = client.getQueryCache().find({ queryKey: keyB, exact: true })!;
    expect(isQueryAccessRefused(queryB)).toBe(true);
    expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(true);

    // Local manual setQueryData on a sibling or on the refused query itself must NOT recover access.
    client.setQueryData(keyA, { rows: ["local-a"] });
    expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(true);
    client.setQueryData(keyB, { rows: ["local-b"] });
    expect(isQueryAccessRefused(queryB)).toBe(true);
    expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(true);

    // A genuine authorized network fetch clears both the query refusal and the scope refusal.
    await client.fetchQuery({ queryKey: keyB, queryFn: /** Confirm authorized fetch recovers access. */ async () => ({ rows: ["server-b"] }) });
    expect(isQueryAccessRefused(queryB)).toBe(false);
    expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(false);
  } finally {
    stop();
  }
});

it("keeps a scope refused after GC/removal of the refusing page while older sibling pages remain cached, and clears when the scope is empty", /** Removing a refused sibling must not expose older cached sibling rows, while wiping the whole scope clears refusal. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const scopePrefix = ["gc-refusal-scope", VIEWER] as const;
  const keyA = [...scopePrefix, "a"] as const;
  const keyB = [...scopePrefix, "b"] as const;

  /** Probe reactive scope-refusal state across sibling removal and full-scope wipe. */
  function ScopeProbe() {
    const refused = useQueryScopeAccessRefused(scopePrefix);
    return <span data-testid="gc-scope">{`refused:${refused}`}</span>;
  }

  render(
    <QueryClientProvider client={client}>
      <ScopeProbe />
    </QueryClientProvider>,
  );

  await act(/** Populate page A then refuse page B with 403. */ async () => {
    await client.fetchQuery({ queryKey: keyA, queryFn: /** Load page A. */ async () => ({ rows: ["a"] }) });
    await client
      .fetchQuery({
        queryKey: keyB,
        queryFn: /** Refuse page B with 403. */ async () => {
          throw new CustomBenchmarkRequestError("Forbidden", 403);
        },
      })
      .catch(/** Ignore expected 403 rejection in test setup. */ () => {});
  });
  expect(screen.getByTestId("gc-scope")).toHaveTextContent("refused:true");

  // GC/removing only the refusing page B while older page A stays cached must keep scope refused.
  await act(/** Remove only page B while page A remains cached. */ async () => {
    client.removeQueries({ queryKey: keyB, exact: true });
  });
  expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(true);
  expect(screen.getByTestId("gc-scope")).toHaveTextContent("refused:true");

  // Once the remaining cached sibling page A is also removed, nothing stale remains so scope clears.
  await act(/** Remove remaining page A so scope cache is empty. */ async () => {
    client.removeQueries({ queryKey: keyA, exact: true });
  });
  await waitFor(/** Confirm scope clears once no cached sibling entries remain. */ () =>
    expect(screen.getByTestId("gc-scope")).toHaveTextContent("refused:false"),
  );
});

it("recovers a refused leaderboard read when Zero re-delivers a regranted row whose server computedAt predates the refusal", /** Client arrival time after refusal lets a regranted Zero row recover even when its server computedAt is older than the refusal. */ async () => {
  let now = 1_700_000_000_000;
  vi.spyOn(Date, "now").mockImplementation(/** Control client clock deterministically. */ () => now);
  const replica = pageReplica(/** Start with no Zero row (revoked) so REST answers. */ () => undefined);
  ports.replica = replica;
  installFakeEventSource();

  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve summary 200 and refuse REST leaderboard page with 403. */ async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/leaderboard/groups/summary")) return jsonResponse(standardGroups, 200);
      if (url.includes("/leaderboard?")) return jsonResponse({ detail: "Forbidden" }, 403);
      return jsonResponse({}, 404);
    }),
  );

  /** Render leaderboard comparison state for recovery assertions. */
  function Probe() {
    const cmp = useLeaderboardComparison({ benchmarkId: BENCHMARK_ID, ownerKind: "custom", devUserId: VIEWER });
    return (
      <span data-testid="lb-state">
        {`status:${cmp.query.status}|rows:${cmp.query.data?.items.length ?? 0}`}
      </span>
    );
  }

  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <Probe />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );

  // REST fallback hits 403 at client time `now = 1_700_000_000_000`.
  await waitFor(/** Confirm REST 403 masked rows and entered error state. */ () =>
    expect(screen.getByTestId("lb-state")).toHaveTextContent("status:error|rows:0"),
  );

  // Advance client clock past refusal: an unconfirmed ("unknown") cached Zero delivery must stay masked.
  now += 5_000;
  await act(/** Deliver locally cached pre-confirmation Zero row ("unknown"). */ async () => {
    replica.publish(/** Deliver unconfirmed stored page. */ (args) => pageRow(args, { calculation: 1 }), "unknown");
  });
  expect(screen.getByTestId("lb-state")).toHaveTextContent("status:error|rows:0");

  // Once Zero delivers a server-confirmed ("complete") row whose server computedAt (1000) predates refusal, recover.
  now += 1_000;
  await act(/** Regrant access via server-confirmed Zero row after refusal. */ async () => {
    replica.publish(/** Deliver server-confirmed stored page with server computedAt = 1000. */ (args) => pageRow(args, { calculation: 1 }), "complete");
  });

  await waitFor(/** Confirm regranted Zero row recovers the view despite older server computedAt. */ () =>
    expect(screen.getByTestId("lb-state")).toHaveTextContent(`status:success|rows:${standardPage.items.length}`),
  );
});

it("masks groupsQuery stale data in LeaderboardGroupBar across a 403 followed by a 503 refetch", /** A persisted 403 refusal on groupsQuery must hide stale groupSettings even after a 503 replaces the current error. */ async () => {
  installFakeEventSource();
  let summaryCalls = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve summary 200 -> 403 -> 503 while keeping REST page 200. */ async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/leaderboard/groups/summary")) {
        summaryCalls += 1;
        if (summaryCalls === 1) return jsonResponse(standardGroups, 200);
        if (summaryCalls === 2) return jsonResponse({ detail: "Forbidden" }, 403);
        return jsonResponse({ detail: "Unavailable" }, 503);
      }
      return jsonResponse({ detail: "Forbidden" }, 403);
    }),
  );

  /** Render effectiveGroupId and selected group name from useLeaderboardComparison. */
  function Probe() {
    const cmp = useLeaderboardComparison({ benchmarkId: BENCHMARK_ID, ownerKind: "custom", devUserId: VIEWER });
    return (
      <span data-testid="summary-state">
        {`group:${cmp.effectiveGroupId ?? "none"}|selected:${cmp.selectedGroup?.name ?? "none"}`}
      </span>
    );
  }

  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <Probe />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial summary loaded. */ () =>
    expect(screen.getByTestId("summary-state")).toHaveTextContent(`group:${standardGroups.groups[0].group_id}`),
  );

  // Refetch summary with 403, then retry with 503: stale summary must stay hidden.
  await client.refetchQueries({ predicate: /** Match summary query. */ (q) => q.queryKey.includes("groups-summary") });
  await client.refetchQueries({ predicate: /** Match summary query for 503 retry. */ (q) => q.queryKey.includes("groups-summary") });

  await waitFor(/** Confirm stale groupSettings remain masked after 403->503. */ () => {
    expect(summaryCalls).toBe(3);
    expect(screen.getByTestId("summary-state")).toHaveTextContent("group:none|selected:none");
  });
});

it("masks retained AnalyzeIssues rows on a same-key 403 refetch and across a subsequent 503", /** AnalyzeIssues must not render cached issues after a 403 refusal even if error state shifts or clears. */ async () => {
  installFakeEventSource();
  const fetchSpy = vi
    .spyOn(datasetApi, "datasetJson")
    .mockResolvedValueOnce([{
      issue_id: "iss-1",
      state: "open",
      tasks: ["t1"],
      where: "w",
      change: "Fix parser",
      expect: "No error",
      configuration: null,
      origin_analysis_id: "an-1",
      group_id: null,
      first_seen_at: "2026-12-01T00:00:00Z",
      last_seen_at: "2026-12-01T00:00:00Z",
      dismissed_reason: null,
      dismissed_at: null,
      may_dismiss: true,
      verdicts: [],
      measured: [],
    }])
    .mockRejectedValueOnce(new CustomBenchmarkRequestError("Forbidden", 403));

  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <AnalyzeIssues source={{ kind: "custom", id: BENCHMARK_ID }} reports={[{ analysisId: "an-1", status: "ready" }]} />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial issue rendered. */ () =>
    expect(screen.getByText(/Fix parser/i)).toBeTruthy(),
  );

  // Refetch hits 403, then simulate a non-error pending/status shift on the same refused query: rows must stay masked.
  await act(/** Trigger 403 refetch on the issues query. */ async () => {
    await client.refetchQueries({ predicate: /** Match issues query. */ (q) => q.queryKey[0] === "improvement-issues" });
  });
  expect(fetchSpy).toHaveBeenCalledTimes(2);
  await waitFor(/** Confirm 403 alert rendered before clearing transient error. */ () =>
    expect(screen.getByRole("alert")).toHaveTextContent(/Forbidden/i),
  );
  await act(/** Clear transient error on the refused query to verify maskRefusedQueryResult still hides retained issues. */ async () => {
    const q = client.getQueryCache().findAll({ queryKey: ["improvement-issues"] })[0]!;
    q.setState({ error: null, status: "pending" });
  });
  expect(screen.queryByText(/Fix parser/i)).toBeNull();
});

it("stamps setState purge refusals at observation time and clears retained refusals when a recreated query succeeds", /** Session purge setState overwrites stale errorUpdatedAt, and a GC-recreated query succeeding clears its retained hash. */ async () => {
  let now = 1_700_000_000_000;
  vi.spyOn(Date, "now").mockImplementation(/** Advance client clock deterministically. */ () => now);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const stop = observeQueryCacheRefusals(client);
  try {
    const scopePrefix = ["purge-stamp-scope", VIEWER] as const;
    const keyA = [...scopePrefix, "a"] as const;
    const keyB = [...scopePrefix, "b"] as const;

    // Key A hits 503 at T0, then succeeds at T1; session purge writes 401 via setState at T2 without moving errorUpdatedAt.
    await expect(
      client.fetchQuery({
        queryKey: keyA,
        queryFn: /** Fail with transient 503 at T0. */ async () => {
          throw new CustomBenchmarkRequestError("Unavailable", 503);
        },
      }),
    ).rejects.toThrow("Unavailable");
    now += 10_000;
    await client.fetchQuery({ queryKey: keyA, queryFn: /** Succeed at T1. */ async () => ({ rows: ["a"] }) });
    now += 10_000;
    const queryA = client.getQueryCache().find({ queryKey: keyA, exact: true })!;
    queryA.setState({ status: "error", error: new CustomBenchmarkRequestError("Unauthorized", 401) });
    expect(getQueryRefusalTimestamp(client, keyA)).toBe(now);

    // Key B hits 403, is removed (retained hash), recreated and succeeds, then removed again: scope must stay clear.
    await client.fetchQuery({ queryKey: keyA, queryFn: /** Re-authorize key A. */ async () => ({ rows: ["a2"] }) });
    await expect(
      client.fetchQuery({
        queryKey: keyB,
        queryFn: /** Refuse key B with 403. */ async () => {
          throw new CustomBenchmarkRequestError("Forbidden", 403);
        },
      }),
    ).rejects.toThrow("Forbidden");
    client.removeQueries({ queryKey: keyB, exact: true });
    expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(true);
    await client.fetchQuery({ queryKey: keyB, queryFn: /** Recreate key B with authorized fetch. */ async () => ({ rows: ["b"] }) });
    client.removeQueries({ queryKey: keyB, exact: true });
    expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(false);
  } finally {
    stop();
  }
});

it("reports pending rather than a fabricated error while a refused first-load summary is retrying", /** Retrying a refused first-load summary with error=null keeps data masked and status pending. */ async () => {
  installFakeEventSource();
  let summaryCalls = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Refuse initial summary with 403 then hold retry open. */ async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/leaderboard/groups/summary")) {
        summaryCalls += 1;
        if (summaryCalls === 1) return jsonResponse({ detail: "Forbidden" }, 403);
        return new Promise<Response>(() => {});
      }
      return jsonResponse({}, 404);
    }),
  );

  /** Render query status and error message for a refused summary retry. */
  function Probe() {
    const cmp = useLeaderboardComparison({ benchmarkId: BENCHMARK_ID, ownerKind: "custom", devUserId: VIEWER });
    return <span data-testid="retry-state">{`status:${cmp.query.status}|error:${cmp.query.error?.message ?? "none"}`}</span>;
  }

  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <Probe />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial 403 error rendered. */ () =>
    expect(screen.getByTestId("retry-state")).toHaveTextContent("status:error|error:Forbidden"),
  );
  // Triggering a real retry ("Try again" / refetch) while error is cleared leaves status pending, not a fabricated error.
  await act(/** Clear error and start a pending retry on the refused summary query. */ async () => {
    const summaryQuery = client.getQueryCache().findAll({ predicate: /** Match summary query. */ (q) => q.queryKey.includes("groups-summary") })[0]!;
    summaryQuery.setState({ error: null, status: "pending" });
  });
  await waitFor(/** Confirm retrying refused summary reports pending with no fabricated error. */ () =>
    expect(screen.getByTestId("retry-state")).toHaveTextContent("status:pending|error:none"),
  );
});

it("keeps an already-shown Zero row masked on repeated complete re-emissions after a REST 403", /** Re-emitting complete for an already-shown Zero row does not advance receivedAt or unmask a denied read. */ async () => {
  let now = 1_700_000_000_000;
  vi.spyOn(Date, "now").mockImplementation(/** Advance client clock deterministically. */ () => now);
  const replica = pageReplica(/** Start with an already-shown stored row at T0. */ (args) => pageRow(args, { calculation: 1 }));
  ports.replica = replica;
  installFakeEventSource();

  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve summary 200 and refuse REST leaderboard page with 403. */ async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/leaderboard/groups/summary")) return jsonResponse(standardGroups, 200);
      return jsonResponse({ detail: "Forbidden" }, 403);
    }),
  );

  /** Render leaderboard comparison probe toggled by tab visibility. */
  function Probe({ enabled }: { readonly enabled: boolean }) {
    const cmp = useLeaderboardComparison({ benchmarkId: BENCHMARK_ID, ownerKind: "custom", devUserId: VIEWER, enabled });
    return <span data-testid="reemit-state">{`status:${cmp.query.status}|rows:${cmp.query.data?.items.length ?? 0}`}</span>;
  }

  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const { rerender } = render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <Probe enabled />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial Zero row rendered at T0. */ () =>
    expect(screen.getByTestId("reemit-state")).toHaveTextContent(`status:success|rows:${standardPage.items.length}`),
  );

  // At T1, a REST refusal lands on the active page key while Zero still holds the pre-revocation row.
  now += 5_000;
  await act(/** Record a 403 refusal on the active leaderboard page key at T1. */ async () => {
    const restKey = [
      "custom-benchmarks",
      VIEWER,
      BENCHMARK_ID,
      "leaderboard",
      { groupId: standardGroups.groups[0].group_id, partitionId: null, revision: null, offset: 0, sort: "", freshAfter: 0 },
    ];
    const q = client.getQueryCache().find({ queryKey: restKey, exact: true })!;
    q.setState({ status: "error", error: new CustomBenchmarkRequestError("Forbidden", 403), errorUpdatedAt: now });
  });
  await waitFor(/** Confirm REST refusal masks the already-shown Zero row. */ () =>
    expect(screen.getByTestId("reemit-state")).toHaveTextContent("status:error|rows:0"),
  );

  // At T2, re-emitting the same pageId must NOT advance receivedAt or unmask it.
  now += 5_000;
  await act(/** Re-emit complete for the same still-present Zero pageId without a rebuild or regrant. */ async () => {
    replica.publish(/** Re-emit stored row with unchanged pageId. */ (args) => pageRow(args, { calculation: 1 }), "complete");
  });
  // Neither the initial re-enable frame nor the settled state may unmask the lagging Zero row.
  expect(screen.getByTestId("reemit-state")).toHaveTextContent(/\|rows:0$/);
  await waitFor(/** Confirm re-enabled tab settles back to masked error with zero rows. */ () =>
    expect(screen.getByTestId("reemit-state")).toHaveTextContent("status:error|rows:0"),
  );

  // At T3, toggling the tab off and back on must preserve the original Zero receipt time and keep the page masked.
  now += 5_000;
  rerender(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <Probe enabled={false} />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );
  rerender(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <Probe enabled />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );
  // Neither the initial re-enable frame nor the settled state may unmask the lagging Zero row.
  expect(screen.getByTestId("reemit-state")).toHaveTextContent(/\|rows:0$/);
  await waitFor(/** Confirm re-enabled tab settles back to masked error with zero rows. */ () =>
    expect(screen.getByTestId("reemit-state")).toHaveTextContent("status:error|rows:0"),
  );

  // At T4, an in-place rebuild delivering a new pageId with complete must advance receivedAt and unmask the new page.
  now += 5_000;
  await act(/** Publish an in-place rebuilt Zero page with a new pageId after the refusal. */ async () => {
    replica.publish(/** Emit rebuilt stored row with new pageId. */ (args) => pageRow(args, { calculation: 2 }), "complete");
  });
  await waitFor(/** Confirm rebuilt pageId unmasks after refusal. */ () =>
    expect(screen.getByTestId("reemit-state")).toHaveTextContent(`status:success|rows:${standardPage.items.length}`),
  );
});

it("keeps refusal tracking attached across unmount/remount, preserves GC'd refusal timestamps, and keeps ModelGroupsLeaderboard closed on 403->503", /** Persistent QueryClient observer blocks detached setQueryData, GC'd refusal timestamps stay readable, and ModelGroupsLeaderboard hides 403->503 summaries. */ async () => {
  const now = 1_700_000_000_000;
  vi.spyOn(Date, "now").mockImplementation(/** Advance client clock deterministically. */ () => now);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });

  /** Attach the persistent QueryClient refusal observer via hook then unmount it. */
  function MountObserver() {
    useObserveQueryRefusals();
    return null;
  }
  const { unmount } = render(
    <QueryClientProvider client={client}>
      <MountObserver />
    </QueryClientProvider>,
  );
  const refusedKey = ["custom-benchmarks", VIEWER, BENCHMARK_ID, "leaderboard", { groupId: "g-1", offset: 0 }] as const;
  await expect(
    client.fetchQuery({
      queryKey: refusedKey,
      queryFn: /** Refuse query with 403. */ async () => {
        throw new CustomBenchmarkRequestError("Forbidden", 403);
      },
    }),
  ).rejects.toThrow("Forbidden");

  // Unmount the only component calling useObserveQueryRefusals, then attempt a manual setQueryData write.
  unmount();
  client.setQueryData(refusedKey, { items: ["leaked"] });
  const masked = maskRefusedQueryResult(client, refusedKey, { data: { items: ["leaked"] }, error: null, isPlaceholderData: false });
  expect(masked.data).toBeUndefined();

  // Removing the refused query from QueryCache must preserve getQueryRefusalTimestamp via retained refusal bucket.
  client.removeQueries({ queryKey: refusedKey, exact: true });
  expect(getQueryRefusalTimestamp(client, refusedKey)).toBe(now);

  // ModelGroupsLeaderboard: summary 200 -> 403 -> 503 must render first, then hide stale summary without claiming empty setup.
  installFakeEventSource();
  let modelSummaryCalls = 0;
  const modelSummary = modelGroupSettingsFixture();
  const modelPage = modelGroupPageFixture();
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve production-shaped model-group opening, page, and summary 200 -> 403 -> 503. */ async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/leaderboard/model-groups/summary")) {
        modelSummaryCalls += 1;
        if (modelSummaryCalls === 1) return jsonResponse(modelSummary, 200);
        if (modelSummaryCalls === 2) return jsonResponse({ detail: "Forbidden" }, 403);
        return jsonResponse({ detail: "Unavailable" }, 503);
      }
      if (url.includes("/leaderboard/model-groups/default")) {
        return jsonResponse({ audience: "custom", settings_ids: { custom: MODEL_SETUP_ID, public: null } }, 200);
      }
      return jsonResponse(modelPage, 200);
    }),
  );

  render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <ModelGroupsLeaderboard benchmarkId={MODEL_BENCHMARK_ID} devUserId={VIEWER} ownerKind="custom" />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );
  // Prove the schema-valid fixture actually rendered before triggering the refusal transition.
  expect(await screen.findByText(savedModelGroup.name)).toBeInTheDocument();
  expect(modelSummaryCalls).toBe(1);

  await act(/** Refetch model-group summary with 403. */ async () => {
    await client.refetchQueries({ predicate: /** Match model-group summary query. */ (q) => q.queryKey.at(-1) === "summary" });
  });
  await waitFor(/** Confirm 403 hides the group and shows settings error instead of empty-setup text. */ () => {
    expect(modelSummaryCalls).toBe(2);
    expect(screen.queryByText(savedModelGroup.name)).toBeNull();
    expect(screen.queryByText("No model groups yet.")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(/Could not load model group settings/);
  });

  await act(/** Follow 403 with a transient 503 retry. */ async () => {
    await client.refetchQueries({ predicate: /** Match model-group summary query for 503 retry. */ (q) => q.queryKey.at(-1) === "summary" });
  });
  await waitFor(/** Confirm 403->503 keeps model-groups scope unavailable and still hides empty-setup text. */ () => {
    expect(modelSummaryCalls).toBe(3);
    expect(screen.queryByText(savedModelGroup.name)).toBeNull();
    expect(screen.queryByText("No model groups yet.")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(/Could not load model group settings/);
  });
});

it("isolates retained refusals by authorization boundary and preserves them across pending re-creation", /** Distinct groups, model-group summaries, and recreated pending queries must not clear a retained Standard page refusal. */ async () => {
  let now = 1_700_000_000_000;
  vi.spyOn(Date, "now").mockImplementation(/** Advance client clock deterministically. */ () => now);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const stop = observeQueryCacheRefusals(client);
  try {
    const keyGroupA = [
      "custom-benchmarks",
      VIEWER,
      BENCHMARK_ID,
      "leaderboard",
      { groupId: "group-a", partitionId: null, revision: null, offset: 0, sort: "", freshAfter: 0 },
    ] as const;
    const keyGroupAOffset50 = [
      "custom-benchmarks",
      VIEWER,
      BENCHMARK_ID,
      "leaderboard",
      { groupId: "group-a", partitionId: null, revision: null, offset: 50, sort: "", freshAfter: 0 },
    ] as const;
    const keyGroupB = [
      "custom-benchmarks",
      VIEWER,
      BENCHMARK_ID,
      "leaderboard",
      { groupId: "group-b", partitionId: null, revision: null, offset: 0, sort: "", freshAfter: 0 },
    ] as const;
    const keyModelSummary = [
      "custom-benchmarks",
      VIEWER,
      BENCHMARK_ID,
      "leaderboard",
      "model-groups",
      "custom",
      "summary",
    ] as const;

    // Group A is refused with 404 at T0 and GC'd/removed.
    const refusedAtA = now;
    await expect(
      client.fetchQuery({
        queryKey: keyGroupA,
        queryFn: /** Refuse group A with 404. */ async () => {
          throw new CustomBenchmarkRequestError("Not Found", 404);
        },
      }),
    ).rejects.toThrow("Not Found");
    client.removeQueries({ queryKey: keyGroupA, exact: true });

    // Group B is refused with 403 at T1 and GC'd/removed — must NOT overwrite group A's retained refusal.
    now += 1_000;
    const refusedAtB = now;
    await expect(
      client.fetchQuery({
        queryKey: keyGroupB,
        queryFn: /** Refuse group B with 403. */ async () => {
          throw new CustomBenchmarkRequestError("Forbidden", 403);
        },
      }),
    ).rejects.toThrow("Forbidden");
    client.removeQueries({ queryKey: keyGroupB, exact: true });

    expect(getQueryRefusalTimestamp(client, keyGroupA)).toBe(refusedAtA);
    expect(getQueryRefusalTimestamp(client, keyGroupB)).toBe(refusedAtB);

    // A 200 on /model-groups/summary (with unavailable: true) must NOT clear Standard group A or B refusals.
    now += 1_000;
    await client.fetchQuery({
      queryKey: keyModelSummary,
      queryFn: /** Return 200 model-group summary marking task scope unavailable. */ async () =>
        modelGroupSettingsFixture({ unavailable: true }),
    });
    expect(getQueryRefusalTimestamp(client, keyGroupA)).toBe(refusedAtA);
    expect(getQueryRefusalTimestamp(client, keyGroupB)).toBe(refusedAtB);

    // Recreating group A's query as pending before its fetch settles must STILL preserve its refusal timestamp
    // and suppress a lagging Zero row received before refusedAtA.
    client.getQueryCache().build(client, { queryKey: keyGroupA });
    expect(getQueryRefusalTimestamp(client, keyGroupA)).toBe(refusedAtA);
    const pendingRest = new QueryObserver<{ items: { id: string }[] } | undefined, Error>(client, {
      queryKey: keyGroupA,
      enabled: false,
    }).getCurrentResult();
    const laggingLive = {
      page: { items: [{ id: "stale-zero-row" }] },
      row: { pageId: "p-a" },
      updatedAt: refusedAtA - 500,
      receivedAt: refusedAtA - 500,
      freshAfter: 0,
      fallbackReady: true,
    };
    const maskedPending = maskedPageReadResult(client, keyGroupA, pendingRest, laggingLive);
    expect(maskedPending.data).toBeUndefined();

    // Completing an authorized fetch for group A (even at offset 50) clears group A while keeping group B refused.
    now += 1_000;
    await client.fetchQuery({
      queryKey: keyGroupAOffset50,
      queryFn: /** Authorize group A page at offset 50. */ async () => ({ items: [] }),
    });
    expect(getQueryRefusalTimestamp(client, keyGroupA)).toBeUndefined();
    expect(getQueryRefusalTimestamp(client, keyGroupB)).toBe(refusedAtB);

    // Dataset parity: dataset-groups keys coalesce offsets/sorts and stay isolated from model-group summaries.
    const dsOffset0 = [
      "dataset-groups",
      VIEWER,
      BENCHMARK_ID,
      { groupId: "ds-g1", partitionId: null, revision: null, offset: 0, sort: "", freshAfter: 0 },
    ] as const;
    const dsOffset50 = [
      "dataset-groups",
      VIEWER,
      BENCHMARK_ID,
      { groupId: "ds-g1", partitionId: null, revision: null, offset: 50, sort: "rank:asc", freshAfter: 10 },
    ] as const;
    const dsModelSummary = [
      "dataset-groups",
      VIEWER,
      BENCHMARK_ID,
      "model-groups",
      "custom",
      "summary",
    ] as const;
    now += 1_000;
    const dsRefusedAt0 = now;
    await expect(
      client.fetchQuery({
        queryKey: dsOffset0,
        queryFn: /** Refuse dataset page offset 0 with 403. */ async () => {
          throw new CustomBenchmarkRequestError("Forbidden", 403);
        },
      }),
    ).rejects.toThrow("Forbidden");

    // A newer refusal on a sibling offset (50) that is then removed must advance getQueryRefusalTimestamp on cached offset 0.
    now += 1_000;
    const dsRefusedAt50 = now;
    await expect(
      client.fetchQuery({
        queryKey: dsOffset50,
        queryFn: /** Refuse dataset page offset 50 with 403 at a newer timestamp. */ async () => {
          throw new CustomBenchmarkRequestError("Forbidden", 403);
        },
      }),
    ).rejects.toThrow("Forbidden");
    client.removeQueries({ queryKey: dsOffset50, exact: true });
    expect(getQueryRefusalTimestamp(client, dsOffset0)).toBe(dsRefusedAt50);
    expect(dsRefusedAt50).toBeGreaterThan(dsRefusedAt0);

    // Removing offset 0 leaves the retained dataset refusal intact across an unrelated dataset model-group summary 200.
    client.removeQueries({ queryKey: dsOffset0, exact: true });
    now += 1_000;
    await client.fetchQuery({
      queryKey: dsModelSummary,
      queryFn: /** Return 200 dataset model-group summary. */ async () => modelGroupSettingsFixture({ unavailable: true }),
    });
    expect(getQueryRefusalTimestamp(client, dsOffset0)).toBe(dsRefusedAt50);

    // An authorized dataset page fetch at offset 50 clears the retained refusal for offset 0 too.
    now += 1_000;
    await client.fetchQuery({
      queryKey: dsOffset50,
      queryFn: /** Authorize dataset page offset 50. */ async () => ({ items: [] }),
    });
    expect(getQueryRefusalTimestamp(client, dsOffset0)).toBeUndefined();

    // Invalidating a purged setState refusal (errorUpdatedAt: 0) after a sibling recovers must NOT re-close the scope.
    const purgeScope = ["purge-invalidate-scope", VIEWER] as const;
    const purgedKey = [...purgeScope, "page-1"] as const;
    const siblingKey = [...purgeScope, "page-2"] as const;
    const purgedQuery = client.getQueryCache().build(client, { queryKey: purgedKey });
    now += 1_000;
    purgedQuery.setState({
      status: "error",
      error: new CustomBenchmarkRequestError("Forbidden", 403),
      errorUpdatedAt: 0,
    });
    expect(isQueryScopeAccessRefused(client, { queryKey: purgeScope })).toBe(true);

    now += 1_000;
    await client.fetchQuery({
      queryKey: siblingKey,
      queryFn: /** Recover scope via sibling fetch. */ async () => ({ ok: true }),
    });
    expect(isQueryScopeAccessRefused(client, { queryKey: purgeScope })).toBe(false);

    now += 1_000;
    await client.invalidateQueries({ queryKey: purgedKey, exact: true, refetchType: "none" });
    expect(isQueryScopeAccessRefused(client, { queryKey: purgeScope })).toBe(false);

    // An explicit setState purge reusing the same error object, updateCount, and rawErrorUpdatedAt must advance refusal time.
    const reuseKey = [
      "custom-benchmarks",
      VIEWER,
      BENCHMARK_ID,
      "leaderboard",
      { groupId: "group-purge-reuse", partitionId: null, revision: null, offset: 0, sort: "", freshAfter: 0 },
    ] as const;
    const sharedErr = new CustomBenchmarkRequestError("Forbidden", 403);
    const reuseQuery = client.getQueryCache().build(client, { queryKey: reuseKey });
    now += 1_000;
    const initialErrAt = now;
    reuseQuery.setState({ status: "error", error: sharedErr, errorUpdatedAt: initialErrAt });
    expect(getQueryRefusalTimestamp(client, reuseKey)).toBe(initialErrAt);

    now += 2_000;
    const betweenZeroAt = now;
    now += 2_000;
    const laterPurgeAt = now;
    reuseQuery.setState({ status: "error", error: sharedErr, errorUpdatedAt: initialErrAt });
    expect(getQueryRefusalTimestamp(client, reuseKey)).toBe(laterPurgeAt);

    const reuseRest = new QueryObserver<{ items: { id: string }[] } | undefined, Error>(client, {
      queryKey: reuseKey,
      enabled: false,
    }).getCurrentResult();
    const betweenLive = {
      page: { items: [{ id: "between-zero-row" }] },
      row: { pageId: "p-between" },
      updatedAt: betweenZeroAt,
      receivedAt: betweenZeroAt,
      freshAfter: 0,
      fallbackReady: true,
    };
    expect(maskedPageReadResult(client, reuseKey, reuseRest, betweenLive).data).toBeUndefined();
  } finally {
    stop();
  }
});

it("preserves same-millisecond event order between REST 403 and confirmed Zero deliveries", /** A confirmed Zero rebuild in the same millisecond after a 403 recovers, while an earlier same-ms row stays masked. */ async () => {
  const fixedNow = 1_700_000_000_000;
  vi.spyOn(Date, "now").mockImplementation(/** Hold client clock at one millisecond to force timestamp ties. */ () => fixedNow);
  const replica = pageReplica(/** Start with stored row calc 1 at fixedNow. */ (args) => pageRow(args, { calculation: 1 }));
  ports.replica = replica;
  installFakeEventSource();

  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve summary 200 and refuse REST leaderboard page with 403. */ async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/leaderboard/groups/summary")) return jsonResponse(standardGroups, 200);
      return jsonResponse({ detail: "Forbidden" }, 403);
    }),
  );

  /** Render leaderboard comparison probe for same-millisecond tie ordering. */
  function TieProbe() {
    const cmp = useLeaderboardComparison({ benchmarkId: BENCHMARK_ID, ownerKind: "custom", devUserId: VIEWER });
    return <span data-testid="tie-state">{`status:${cmp.query.status}|rows:${cmp.query.data?.items.length ?? 0}`}</span>;
  }

  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}>
        <LiveEventsProvider>
          <TieProbe />
        </LiveEventsProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial Zero row rendered at fixedNow. */ () =>
    expect(screen.getByTestId("tie-state")).toHaveTextContent(`status:success|rows:${standardPage.items.length}`),
  );

  // REST 403 lands in the exact same millisecond after the initial Zero row -> must mask it.
  await act(/** Record 403 refusal at identical fixedNow timestamp. */ async () => {
    const restKey = [
      "custom-benchmarks",
      VIEWER,
      BENCHMARK_ID,
      "leaderboard",
      { groupId: standardGroups.groups[0].group_id, partitionId: null, revision: null, offset: 0, sort: "", freshAfter: 0 },
    ];
    const q = client.getQueryCache().find({ queryKey: restKey, exact: true })!;
    q.setState({ status: "error", error: new CustomBenchmarkRequestError("Forbidden", 403), errorUpdatedAt: fixedNow });
  });
  await waitFor(/** Confirm same-ms refusal masks earlier same-ms Zero row. */ () =>
    expect(screen.getByTestId("tie-state")).toHaveTextContent("status:error|rows:0"),
  );

  // Confirmed Zero rebuild arrives in the exact same millisecond AFTER the 403 -> must recover via monotonic event order.
  await act(/** Emit confirmed rebuilt row at identical fixedNow timestamp. */ async () => {
    replica.publish(/** Emit rebuilt stored row calc 2 at same millisecond. */ (args) => pageRow(args, { calculation: 2 }), "complete");
  });
  await waitFor(/** Confirm same-ms post-refusal Zero rebuild recovers the page. */ () =>
    expect(screen.getByTestId("tie-state")).toHaveTextContent(`status:success|rows:${standardPage.items.length}`),
  );
});
