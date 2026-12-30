import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZeroReadProvider } from "@/lib/zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "@/lib/zero-reads.test-support";
import * as api from "./custom-benchmarks-client";
import { customBenchmarkKeys, useCustomBenchmarks, useSharedBenchmarks } from "./custom-benchmarks-hooks";
import { customBenchmark, zeroCustomBenchmark } from "./custom-benchmarks.test-support";

vi.mock("@/lib/identity", /** Switch the identity through the fake replica's viewer id. */ async () => {
  const { sync } = await import("@/lib/zero-reads.test-support");
  return { useIdentity: /** The viewer for this render. */ () => ({
    identity: { userId: sync.userId, role: "contributor", canReview: false }, isDevelopment: true,
  }) };
});
vi.mock("@rocicorp/zero", /** Keep the real query registry and replace just the transport. */ async (original) => ({
  ...await original<typeof import("@rocicorp/zero")>(),
  ...(await import("@/lib/zero-reads.test-support")).zeroModule,
}));

afterEach(/** Restore the fake replica and HTTP method spies. */ () => {
  resetSync();
  vi.restoreAllMocks();
});

/** Exercise both hooks with the real provider and a controlled Zero view delivery. */
function mountLists() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Mint a token for the active viewer. */ async () =>
    Response.json({ token: syncJwt("test-token") })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const mine = vi.spyOn(api, "fetchCustomBenchmarks").mockResolvedValue([]);
  const shared = vi.spyOn(api, "fetchSharedCustomBenchmarks").mockResolvedValue([]);
  /** Keep the cache across account and connection transitions. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}><ZeroReadProvider>{children}</ZeroReadProvider></QueryClientProvider>;
  }
  const hook = renderHook(/** Read the same feeds mounted on Hub. */ ({ enabled }) => ({
    mine: useCustomBenchmarks(sync.userId, enabled),
    shared: useSharedBenchmarks(sync.userId),
  }), { wrapper: Wrapper, initialProps: { enabled: true } });
  return { ...hook, client, mine, shared };
}

/** Wait for the two active subscriptions before delivering a snapshot. */
async function benchmarkListeners() {
  /** Find the current listener for one real registered query. */
  function listener(name: string) {
    const view = sync.views.findLast(/** Match the name sent to Zero. */ view =>
      (view.query as { query?: { queryName?: string } }).query?.queryName === name);
    const active = view?.listeners.at(-1);
    if (!active) throw new Error(`No listener for ${name}`);
    return active;
  }
  return waitFor(/** Resolve when both listeners can receive an answer. */ () => ({
    mine: listener("customBenchmarks.own"),
    shared: listener("customBenchmarks.shared"),
  }), { timeout: 650 });
}

it("waits for Zero, updates both lists on delivery, and hides earlier viewer rows", async () => {
  const { result, rerender, mine, shared } = mountLists();
  expect(result.current.mine.isPending).toBe(true);
  expect(result.current.shared.isPending).toBe(true);
  expect(mine).not.toHaveBeenCalled();
  expect(shared).not.toHaveBeenCalled();

  const listeners = await benchmarkListeners();
  const owned = zeroCustomBenchmark({ ownerId: sync.userId, name: "Owned" });
  const grant = zeroCustomBenchmark({
    benchmarkId: "2d0c1e2f-0000-4000-8000-00000000c0de",
    ownerId: "bob",
    name: "Shared",
    viewerShare: [{ userId: sync.userId, canEdit: true }],
  });
  act(/** Deliver the first complete snapshots. */ () => {
    listeners.mine([owned], "complete");
    listeners.shared([grant], "complete");
  });
  expect(result.current.mine.data?.[0]).toMatchObject({ name: "Owned", canShare: true });
  expect(result.current.shared.data?.[0]).toMatchObject({ name: "Shared", canEdit: true, canShare: false });

  const created = zeroCustomBenchmark({ ownerId: sync.userId, name: "Created", benchmarkId: grant.benchmarkId });
  act(/** Deliver a newly created row and remove the last explicit share. */ () => {
    listeners.mine([created, owned], "complete");
    listeners.shared([], "complete");
  });
  expect(result.current.mine.data?.map(/** Read the displayed ordering. */ row => row.name)).toEqual(["Created", "Owned"]);
  expect(result.current.shared.data).toEqual([]);
  act(/** Deliver removal of an archived benchmark. */ () => listeners.mine([owned], "complete"));
  expect(result.current.mine.data?.map(/** Read the remaining title. */ row => row.name)).toEqual(["Owned"]);

  rerender({ enabled: false });
  expect(result.current.mine.data).toBeUndefined();
  sync.userId = "bob";
  rerender({ enabled: true });
  expect(result.current.mine.data).toBeUndefined();
  expect(result.current.shared.data).toBeUndefined();
  expect(mine).not.toHaveBeenCalled();
  expect(shared).not.toHaveBeenCalled();
});

it("masks both old REST lists after a disconnect and uses fresh replica rows after reconnect", async () => {
  const { result, client, mine, shared } = mountLists();
  const listeners = await benchmarkListeners();
  const old = [customBenchmark({ name: "Pre-revocation cache" })];
  act(/** Seed fallback answers that predate successful live reads. */ () => {
    client.setQueryData(customBenchmarkKeys.list(sync.userId), old);
    client.setQueryData(customBenchmarkKeys.shared(sync.userId), old);
    listeners.mine([zeroCustomBenchmark({ ownerId: sync.userId, name: "Replica own" })], "complete");
    listeners.shared([], "complete");
  });
  expect(result.current.mine.data?.[0]?.name).toBe("Replica own");
  expect(result.current.shared.data).toEqual([]);
  mine.mockResolvedValue([customBenchmark({ name: "Fresh REST own" })]);
  act(/** Switch both readers to the disconnected fallback. */ () => connectTo("disconnected"));
  expect(result.current.mine.data).toBeUndefined();
  expect(result.current.shared.data).toBeUndefined();
  await waitFor(/** Wait for both replacement answers. */ () => {
    expect(result.current.mine.data?.[0]?.name).toBe("Fresh REST own");
    expect(result.current.shared.data).toEqual([]);
  }, { timeout: 650 });

  mine.mockResolvedValue([]);
  shared.mockResolvedValue([customBenchmark({ ownerId: "bob", name: "Fresh REST grant" })]);
  await act(/** Invalidate the existing prefix as a benchmark write does. */ async () => {
    await client.invalidateQueries({ queryKey: customBenchmarkKeys.all(sync.userId) });
  });
  expect(result.current.mine.data).toEqual([]);
  expect(result.current.shared.data?.[0]?.name).toBe("Fresh REST grant");
  act(/** Reconnect and deliver the next complete snapshots. */ () => connectTo("connected"));
  const reconnected = await benchmarkListeners();
  act(/** Replace the fallback with the current replica feeds. */ () => {
    reconnected.mine([zeroCustomBenchmark({ ownerId: sync.userId, name: "Reconnected" })], "complete");
    reconnected.shared([], "complete");
  });
  expect(result.current.mine.data?.[0]?.name).toBe("Reconnected");
  expect(result.current.shared.data).toEqual([]);
});

it.each(["mine", "shared"] as const)("discards the in-flight %s fallback after Zero answers", async (list) => {
  const view = mountLists();
  const initial = Promise.withResolvers<api.CustomBenchmark[]>();
  const replacement = Promise.withResolvers<api.CustomBenchmark[]>();
  const fetchList = view[list];
  const key = list === "mine" ? customBenchmarkKeys.list(sync.userId) : customBenchmarkKeys.shared(sync.userId);
  fetchList.mockReturnValueOnce(initial.promise).mockReturnValue(replacement.promise);

  const deliver = (await benchmarkListeners())[list];
  act(/** An incomplete snapshot lets the initial REST read start. */ () => deliver([], "incomplete"));
  await waitFor(/** Wait for the request that started before Zero answered. */ () => {
    expect(view.result.current[list].fetchStatus).toBe("fetching");
  }, { timeout: 500 });
  act(/** Zero now answers with no matching benchmarks. */ () => deliver([], "complete"));
  expect(view.result.current[list].data).toEqual([]);
  act(/** Lose the replica before the first request settles. */ () => connectTo("disconnected"));

  await act(/** Settle the original response even if the client canceled it. */ async () => {
    initial.resolve([customBenchmark({ name: "Old REST benchmark" })]);
    await initial.promise;
  });
  expect(view.client.getQueryData(key)).toBeUndefined();
  expect(view.result.current[list].data).toBeUndefined();

  const fresh = customBenchmark({ name: "Fresh REST benchmark" });
  await act(/** A new authorized REST answer can populate the list. */ async () => {
    replacement.resolve([fresh]);
    await replacement.promise;
  });
  await waitFor(/** Confirm fallback now displays the replacement. */ () => {
    expect(view.result.current[list].data).toEqual([fresh]);
  }, { timeout: 500 });
});
