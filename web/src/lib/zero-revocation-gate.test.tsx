import { notifyManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useRefinementEvalMembers } from "@/components/task-qa/refinement-eval-members";
import { useCanonicalTaskPage } from "@/data/canonical-task-page";
import { corpusTasksKey, useCorpusTasks } from "@/data/corpus-task-hooks";
import { customBenchmarkKeys } from "@/data/custom-benchmark-keys";
import { useCustomBenchmarkMembers } from "@/data/custom-benchmark-members-hooks";
import * as customApi from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import {
  isQueryAccessRefused,
  isQueryScopeAccessRefused,
  keyRefusal,
  observeQueryCacheRefusals,
  recordWriteRefusal,
  useKeyRefusal,
} from "@/lib/zero-revocation-gate";

const zeroMocks = vi.hoisted(/** Create hoisted Zero member mocks for revocation gate tests. */ () => ({
  canonicalPage: vi.fn(),
  customList: vi.fn(),
  customPage: vi.fn(),
  providerRevokedAt: vi.fn<() => number | undefined>(() => undefined),
}));

vi.mock("@/lib/live-events", /** Stub live-event subscriptions for unit tests. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/live-events")>();
  return {
    ...actual,
    useLiveSubjects: /** No-op live subject subscription. */ () => {},
  };
});

vi.mock("@/lib/zero-reads", /** Mock Zero member hooks for revocation gate tests. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...actual,
    useZeroCanonicalMemberPage: /** Forward canonical page query to the hoisted mock. */ (
      ...args: unknown[]
    ) => zeroMocks.canonicalPage(...args),
    useZeroCustomMemberList: /** Forward custom member list query to the hoisted mock. */ (
      ...args: unknown[]
    ) => zeroMocks.customList(...args),
    useZeroCustomMemberPage: /** Forward custom member page query to the hoisted mock. */ (
      ...args: unknown[]
    ) => zeroMocks.customPage(...args),
    useZeroReadRevokedAt: /** Forward provider revocation timestamp to the hoisted mock. */ () =>
      zeroMocks.providerRevokedAt(),
  };
});

const DATASET_ID = "33333333-3333-4333-8333-333333333333";
const BENCHMARK_ID = "55555555-5555-4555-8555-555555555555";

/** Build one fixture canonical REST task page. */
function makeCanonicalPage(name: string): datasetApi.CorpusTaskPage {
  return {
    items: [
      {
        id: "44444444-4444-4444-8444-444444444441",
        org: "acme",
        name,
        title: name,
        domain: null,
        category: null,
        difficulty: null,
        state: "accepted",
        version: 1,
        digest: "sha256:canonical",
        tags: [],
        appSlugs: [],
        createdAt: "2026-12-01T00:00:00Z",
        provenance: "benchmark_reference",
        visibility: "benchmark",
        contributorId: "alice",
        isFork: false,
        sourceBenchmark: null,
        forkOrigin: null,
        memberCounts: { runCount: 0, gradedTrialCount: 0 },
        runReadiness: { runnable: true, admission: "accepted", reason: null },
      },
    ],
    total: 1,
    limit: 50,
    offset: 0,
  };
}

/** Build one fixture custom benchmark member page. */
function makeCustomMemberPage(name: string): customApi.CustomBenchmarkMemberPage {
  return {
    items: [
      {
        ordinal: 1,
        runCount: 0,
        gradedTrialCount: 0,
        canRun: true,
        task: {
          id: "66666666-6666-4666-8666-666666666661",
          org: "acme",
          name,
          title: name,
          domain: null,
          category: null,
          difficulty: null,
          state: "accepted",
          version: 1,
          digest: "sha256:custom",
          tags: [],
          appSlugs: [],
          createdAt: "2026-12-01T00:00:00Z",
          provenance: "benchmark_reference",
          primaryDomainKey: null,
          primaryCapabilityKey: null,
          visibility: "benchmark",
          contributorId: "alice",
          isFork: false,
          sourceBenchmark: null,
          forkOrigin: null,
        },
      },
    ],
    total: 1,
    limit: 100,
    offset: 0,
  };
}

beforeEach(/** Reset mocks before each revocation gate test. */ () => {
  vi.restoreAllMocks();
  zeroMocks.canonicalPage.mockReset();
  zeroMocks.customList.mockReset();
  zeroMocks.customPage.mockReset();
  zeroMocks.providerRevokedAt.mockReset();
  zeroMocks.providerRevokedAt.mockReturnValue(undefined);
});

afterEach(/** Unmount rendered trees after each test. */ () => {
  cleanup();
});

it("masks cached canonical REST page rows on Zero revocation until a fresh REST read confirms access", /** Canonical member pages use the shared revocation gate to hide cached REST rows on revoke and 403. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const stalePage = makeCanonicalPage("stale-canonical-task");
  client.setQueryData(corpusTasksKey("alice", { ...query, includeMemberCounts: true }), stalePage);

  let rejectRest!: (error: Error) => void;
  const fetchSpy = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementationOnce(
    /** Hold post-revocation canonical REST check open so cached rows stay masked. */
    () => new Promise((_, reject) => { rejectRest = reject; }),
  );
  zeroMocks.canonicalPage.mockReturnValue({ zeroReadRevokedAt: Date.now() });

  /** Render canonical page visibility and error state. */
  function Probe() {
    const page = useCanonicalTaskPage("alice", query, true, false);
    if (page.isPending) return <span data-testid="state">pending</span>;
    if (page.error) return <span data-testid="state">{`err:${page.error.message}|rows:${page.data?.items.length ?? 0}`}</span>;
    return <span data-testid="state">{`rows:${page.data?.items.map(/** Select name. */ (t) => t.name).join(",") ?? ""}`}</span>;
  }

  render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm fresh REST fetch started despite fresh cache. */ () => expect(fetchSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByTestId("state")).toHaveTextContent("pending");

  rejectRest(new Error("403 Forbidden"));
  await waitFor(/** Confirm error renders with zero leaked cached rows. */ () => expect(screen.getByTestId("state")).toHaveTextContent("err:403 Forbidden|rows:0"));

  // A subsequent successful REST retry restores fresh rows.
  fetchSpy.mockResolvedValue(makeCanonicalPage("fresh-canonical-task"));
  await client.refetchQueries({ queryKey: corpusTasksKey("alice", { ...query, includeMemberCounts: true }) });
  await waitFor(/** Confirm fresh authorized rows render after 200. */ () => expect(screen.getByTestId("state")).toHaveTextContent("rows:fresh-canonical-task"));
});

it("refuses an authorized counted GET that omits a member's counts", async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0, domain: "finance" };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  zeroMocks.canonicalPage.mockReturnValue(undefined);
  const missing = makeCanonicalPage("missing-facts");
  const fetchPage = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
    ...missing, items: [{ ...missing.items[0], memberCounts: undefined }],
  });
  const names = vi.spyOn(datasetApi, "fetchBenchmarkTaskNames");

  /** Expose only the page's authorized result and error. */
  function Probe() {
    const page = useCanonicalTaskPage("alice", query);
    return <span data-testid="state">{`rows:${page.data?.items.length ?? 0}|err:${page.error?.message ?? "none"}`}</span>;
  }

  render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:0|err:Canonical task page facts are unavailable"));
  expect(fetchPage).toHaveBeenCalledTimes(1);
  expect(fetchPage).toHaveBeenCalledWith({ ...query, includeMemberCounts: true }, expect.anything());
  expect(names).not.toHaveBeenCalled();
});

it("keeps source as rest during canonical revocation so page-1 reset fires directly from zero", /** Canonical tasks transition source directly zero->rest without undefined so pagination resets. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 50, after: 50 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const observedSources: Array<"zero" | "rest" | undefined> = [];
  zeroMocks.canonicalPage.mockReturnValue({
    items: [
      {
        taskId: "44444444-4444-4444-8444-444444444441",
        org: "acme",
        name: "zero-task",
        title: "Zero Task",
        domain: null,
        category: null,
        difficulty: null,
        state: "accepted",
        version: 1,
        digest: "sha256:zero",
        tags: [],
        appSlugs: [],
        createdAt: Date.parse("2026-12-01T00:00:00Z"),
        provenance: "benchmark_reference",
        visibility: "benchmark",
        signedInRunCount: 0,
        signedInGradedTrialCount: 0,
        runReadiness: { runnable: true, reasons: [] },
      },
    ],
    total: 100,
    next: null,
  });

  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
    /** Keep post-revocation REST pending so source is checked during awaitingFreshRest. */
    () => new Promise(() => {}),
  );

  /** Record every observed source value across renders. */
  function Probe() {
    const page = useCanonicalTaskPage("alice", query, true, false);
    if (observedSources[observedSources.length - 1] !== page.source) {
      observedSources.push(page.source);
    }
    return <span data-testid="src">{`${page.source ?? "none"}|pending:${page.isPending}`}</span>;
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("src")).toHaveTextContent("zero|pending:false");

  zeroMocks.canonicalPage.mockReturnValue({ zeroReadRevokedAt: Date.now() });
  rerender(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm source switched straight to rest while awaiting fresh REST. */ () =>
    expect(screen.getByTestId("src")).toHaveTextContent("rest|pending:true"),
  );
  expect(observedSources).toEqual(["zero", "rest"]);
});

it("cancels an in-flight pre-revocation REST read and refuses to unmask its late response", /** Revocation cancels pending pre-revocation REST reads and starts a fresh post-revocation check. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });

  let resolveOld!: (page: datasetApi.CorpusTaskPage) => void;
  let oldAborted = false;
  let rejectFresh!: (error: Error) => void;
  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockImplementationOnce(
      /** Hold pre-revocation REST fetch open and track abort signal. */
      (_q, signal) =>
        new Promise((resolve) => {
          signal?.addEventListener("abort", /** Record pre-revocation fetch abort. */ () => {
            oldAborted = true;
          });
          resolveOld = resolve;
        }),
    )
    .mockImplementationOnce(
      /** Hold fresh post-revocation REST fetch open until explicitly settled. */
      () => new Promise((_, reject) => { rejectFresh = reject; }),
    );

  // Start in non-revoked REST fallback so the pre-revocation fetch is in flight.
  zeroMocks.canonicalPage.mockReturnValue(undefined);

  /** Render canonical task rows and errors. */
  function Probe() {
    const page = useCanonicalTaskPage("alice", query, true, false);
    if (page.isPending) return <span data-testid="state">pending</span>;
    if (page.error) return <span data-testid="state">{`err:${page.error.message}|rows:${page.data?.items.length ?? 0}`}</span>;
    return <span data-testid="state">{`rows:${page.data?.items.map(/** Select name. */ (t) => t.name).join(",") ?? ""}`}</span>;
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm pre-revocation REST request started. */ () => expect(fetchSpy).toHaveBeenCalledTimes(1));

  // Revocation arrives while the pre-revocation REST request is still in flight.
  zeroMocks.canonicalPage.mockReturnValue({ zeroReadRevokedAt: Date.now() });
  rerender(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm old request aborted and fresh post-revocation request started. */ () => {
    expect(oldAborted).toBe(true);
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });

  // Even if the cancelled pre-revocation promise resolves now, its rows must never appear.
  resolveOld(makeCanonicalPage("pre-revocation-leak"));
  await Promise.resolve();
  expect(screen.getByTestId("state")).toHaveTextContent("pending");

  rejectFresh(new Error("403 Forbidden"));
  await waitFor(/** Confirm post-revocation 403 surfaces with zero leaked rows. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("err:403 Forbidden|rows:0"),
  );
});

it("hides rows again when a post-revocation REST 200 is later followed by a 403 across all gated hooks", /** Later 403 refetches fail closed on custom members, canonical pages, and refinement picker. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const revokedAt = Date.now();
  zeroMocks.customList.mockReturnValue({ zeroReadRevokedAt: revokedAt });
  zeroMocks.customPage.mockReturnValue({ zeroReadRevokedAt: revokedAt });
  zeroMocks.canonicalPage.mockReturnValue({ zeroReadRevokedAt: revokedAt });

  const customFetch = vi
    .spyOn(customApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce(makeCustomMemberPage("authorized-list-row"))
    .mockResolvedValueOnce(makeCustomMemberPage("authorized-picker-row"))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("503 Service Unavailable", 503))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("503 Service Unavailable", 503));
  const canonicalFetch = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockResolvedValueOnce(makeCanonicalPage("authorized-canonical-row"))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("503 Service Unavailable", 503));

  /** Render custom member list, refinement picker, and canonical page states. */
  function Probe() {
    const list = useCustomBenchmarkMembers("alice", BENCHMARK_ID, true);
    const picker = useRefinementEvalMembers("base", BENCHMARK_ID, true);
    const canonical = useCanonicalTaskPage("alice", query, true, false);
    return (
      <div>
        <span data-testid="list">{`rows:${list.data?.length ?? 0}|err:${list.error?.message ?? "none"}`}</span>
        <span data-testid="picker">{`rows:${picker.members.data?.items.length ?? 0}|err:${picker.members.error?.message ?? "none"}`}</span>
        <span data-testid="canonical">{`rows:${canonical.data?.items.length ?? 0}|err:${canonical.error?.message ?? "none"}`}</span>
      </div>
    );
  }

  render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial post-revocation 200 renders rows on all three hooks. */ () => {
    expect(screen.getByTestId("list")).toHaveTextContent("rows:1|err:none");
    expect(screen.getByTestId("picker")).toHaveTextContent("rows:1|err:none");
    expect(screen.getByTestId("canonical")).toHaveTextContent("rows:1|err:none");
  });

  // Subsequent 403 refetch hides previously authorized rows on all three hooks.
  await client.refetchQueries();
  await waitFor(/** Confirm 403 hides rows on custom list, refinement picker, and canonical page. */ () => {
    expect(screen.getByTestId("list")).toHaveTextContent("rows:0|err:403 Forbidden");
    expect(screen.getByTestId("picker")).toHaveTextContent("rows:0|err:403 Forbidden");
    expect(screen.getByTestId("canonical")).toHaveTextContent("rows:0|err:403 Forbidden");
  });

  // A transient 503 after 403 must not resurrect the refused rows.
  await client.refetchQueries();
  await waitFor(/** Confirm 503 after 403 keeps refused rows hidden on all three hooks. */ () => {
    expect(screen.getByTestId("list")).toHaveTextContent("rows:0|err:503 Service Unavailable");
    expect(screen.getByTestId("picker")).toHaveTextContent("rows:0|err:503 Service Unavailable");
    expect(screen.getByTestId("canonical")).toHaveTextContent("rows:0|err:503 Service Unavailable");
  });
  expect(customFetch).toHaveBeenCalledTimes(6);
  expect(canonicalFetch).toHaveBeenCalledTimes(3);
});

it("wipes pre-revocation REST cache so Zero reconnect and disconnect cannot resurrect stale rows", /** Removing the query at revocation prevents cached rows from reappearing after revokedAt clears. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData(corpusTasksKey("alice", { ...query, includeMemberCounts: true }), makeCanonicalPage("stale-before-revoke"));

  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockImplementationOnce(/** Keep post-disconnect REST pending to assert stale cache is gone. */ () => new Promise(() => {}));

  zeroMocks.canonicalPage.mockReturnValue({ zeroReadRevokedAt: Date.now() });

  /** Render canonical rows and pending state. */
  function Probe() {
    const page = useCanonicalTaskPage("alice", query, true, false);
    return (
      <span data-testid="state">{`pending:${page.isPending}|rows:${page.data?.items.length ?? 0}|err:${page.error?.message ?? "none"}`}</span>
    );
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm post-revocation 403 surfaces with zero cached rows. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("pending:false|rows:0|err:403 Forbidden"),
  );

  // Zero reconnects with an empty authorized page, clearing revokedAt.
  zeroMocks.canonicalPage.mockReturnValue({ items: [], total: 0, next: null });
  rerender(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("state")).toHaveTextContent("pending:false|rows:0|err:none");

  // Zero then disconnects without a revocation marker: stale pre-revocation cache must still be gone.
  zeroMocks.canonicalPage.mockReturnValue(undefined);
  rerender(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm fresh REST fetch runs and zero stale pre-revocation rows reappear. */ () =>
    expect(fetchSpy).toHaveBeenCalledTimes(2),
  );
  expect(screen.getByTestId("state")).toHaveTextContent("rows:0");
  expect(client.getQueryData(corpusTasksKey("alice", { ...query, includeMemberCounts: true }))).toBeUndefined();
});

it("wipes pre-revocation REST cache on sibling pages when provider revocation is active across reconnect and disconnect", /** Provider revocation clears sibling-page cached REST rows even if the reconnected client answers before disconnecting. */ async () => {
  const siblingQuery = { datasetId: DATASET_ID, limit: 50, offset: 50 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData(corpusTasksKey("alice", { ...siblingQuery, includeMemberCounts: true }), makeCanonicalPage("stale-sibling-page"));

  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockImplementationOnce(/** Keep post-disconnect REST pending so any leaked cache would render. */ () => new Promise(() => {}));

  // A sibling page mounts after a provider revocation on a reconnected Zero client delivering rows.
  zeroMocks.providerRevokedAt.mockReturnValue(Date.now());
  zeroMocks.canonicalPage.mockReturnValue({ items: [], total: 0, next: null });

  /** Render sibling canonical page state. */
  function Probe() {
    const page = useCanonicalTaskPage("alice", siblingQuery, true, false);
    return (
      <span data-testid="state">{`pending:${page.isPending}|rows:${page.data?.items.length ?? 0}|names:${page.data?.items.map(/** Select name. */ (t) => t.name).join(",") ?? ""}`}</span>
    );
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  // Provider revocation wipes the sibling page's pre-revocation cache even while Zero serves rows.
  await waitFor(/** Confirm sibling page's pre-revocation cache was cleared. */ () =>
    expect(client.getQueryData(corpusTasksKey("alice", { ...siblingQuery, includeMemberCounts: true }))).toBeUndefined(),
  );
  expect(fetchSpy).not.toHaveBeenCalled();

  // Reconnected Zero client disconnects without returning a revocation marker.
  zeroMocks.canonicalPage.mockReturnValue(undefined);
  rerender(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm fresh REST fetch starts with zero pre-revocation rows shown. */ () =>
    expect(fetchSpy).toHaveBeenCalledTimes(1),
  );
  expect(screen.getByTestId("state")).toHaveTextContent("pending:true|rows:0|names:");
});

it("keeps refused canonical rows hidden across unmount and remount after 200 -> 403 -> 503 until a fresh 200 succeeds", /** Persisted QueryClient refusal state stops remounts from revealing stale cached canonical rows. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  zeroMocks.canonicalPage.mockReturnValue(undefined);
  let resolveReauthorized!: (page: datasetApi.CorpusTaskPage) => void;
  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockResolvedValueOnce(makeCanonicalPage("initially-authorized"))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("503 Service Unavailable", 503))
    .mockImplementationOnce(
      /** Hold remount refetch open so refused rows stay hidden until the fresh 200 settles. */
      () => new Promise((resolve) => { resolveReauthorized = resolve; }),
    );

  /** Render canonical rows and error state. */
  function Probe() {
    const page = useCanonicalTaskPage("alice", query, true, false);
    return (
      <span data-testid="state">{`rows:${page.data?.items.length ?? 0}|names:${page.data?.items.map(/** Select name. */ (t) => t.name).join(",") ?? ""}|err:${page.error?.message ?? "none"}`}</span>
    );
  }

  const first = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial 200 renders rows. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("rows:1|names:initially-authorized|err:none"),
  );

  await client.refetchQueries({ queryKey: corpusTasksKey("alice", { ...query, includeMemberCounts: true }) });
  await waitFor(/** Confirm 403 hides rows. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("rows:0|names:|err:403 Forbidden"),
  );

  await client.refetchQueries({ queryKey: corpusTasksKey("alice", { ...query, includeMemberCounts: true }) });
  await waitFor(/** Confirm 503 keeps refused rows hidden. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("rows:0|names:|err:503 Service Unavailable"),
  );

  // Unmount and remount while QueryClient still retains the pre-403 data alongside the 503 error.
  first.unmount();
  render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm remount starts a fresh fetch while keeping refused rows hidden. */ () =>
    expect(fetchSpy).toHaveBeenCalledTimes(4),
  );
  expect(screen.getByTestId("state")).toHaveTextContent("rows:0|names:|err:503 Service Unavailable");

  // Fresh 200 clears the persisted refusal and displays the new rows.
  resolveReauthorized(makeCanonicalPage("reauthorized-fresh"));
  await waitFor(/** Confirm fresh 200 restores authorized rows after remount. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("rows:1|names:reauthorized-fresh|err:none"),
  );
});

it("scopes persisted refusals to the cached Query instance so a fresh 200 renders after GC", /** Removing and recreating the Query resets its refusal state so the first fresh 200 is visible. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  zeroMocks.canonicalPage.mockReturnValue(undefined);
  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockResolvedValueOnce(makeCanonicalPage("first-authorized"))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockResolvedValueOnce(makeCanonicalPage("after-gc-authorized"));

  /** Render canonical rows and error state. */
  function Probe() {
    const page = useCanonicalTaskPage("alice", query, true, false);
    return (
      <span data-testid="state">{`rows:${page.data?.items.length ?? 0}|names:${page.data?.items.map(/** Select name. */ (t) => t.name).join(",") ?? ""}|err:${page.error?.message ?? "none"}`}</span>
    );
  }

  const first = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial 200 renders rows. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("rows:1|names:first-authorized|err:none"),
  );

  await client.refetchQueries({ queryKey: corpusTasksKey("alice", { ...query, includeMemberCounts: true }) });
  await waitFor(/** Confirm 403 hides rows and records the refusal on the cached Query instance. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("rows:0|names:|err:403 Forbidden"),
  );

  // Simulate navigating away until React Query garbage-collects the refused Query entry.
  first.unmount();
  client.removeQueries({ queryKey: corpusTasksKey("alice", { ...query, includeMemberCounts: true }), exact: true });

  // Returning later creates a new Query (dataUpdateCount restarts at 0 -> 1); its first 200 must show.
  render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm first fresh 200 on the recreated Query renders immediately. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("rows:1|names:after-gc-authorized|err:none"),
  );
  expect(fetchSpy).toHaveBeenCalledTimes(3);
});

it("wipes every cached refinement picker offset page on revocation even after resetting to page 1", /** Scoped revocation reset removes both offset 0 and page-2 offset 100 caches when revoking from page 2. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const offset0Key = ["refinement-eval-tasks", "base", BENCHMARK_ID, 0] as const;
  const offset100Key = ["refinement-eval-tasks", "base", BENCHMARK_ID, 100] as const;
  client.setQueryData(offset0Key, makeCustomMemberPage("stale-offset-0"));
  client.setQueryData(offset100Key, makeCustomMemberPage("stale-offset-100"));

  zeroMocks.customPage.mockReturnValue({
    items: [{ taskId: "t-0", name: "zero-page-1" }],
    total: 150,
    next: 99,
  });
  vi.spyOn(customApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold post-revocation REST pending while asserting cached offsets were wiped. */
    () => new Promise(() => {}),
  );

  let controls!: ReturnType<typeof useRefinementEvalMembers>;
  /** Render picker page number and capture pagination controls. */
  function Probe() {
    controls = useRefinementEvalMembers("base", BENCHMARK_ID, true);
    return <span data-testid="page">{`p:${controls.page}|rows:${controls.members.data?.items.length ?? 0}`}</span>;
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("page")).toHaveTextContent("p:1|rows:1");

  // Advance to page 2 (offset 100) while Zero is active.
  controls.next();
  rerender(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm picker moved to page 2. */ () => expect(screen.getByTestId("page")).toHaveTextContent("p:2|rows:1"));

  // Revocation resets pagination to page 1 (offset 0) and must wipe BOTH offset 0 and offset 100 caches.
  zeroMocks.customPage.mockReturnValue({ zeroReadRevokedAt: Date.now() });
  rerender(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm both offset 0 and offset 100 pre-revocation caches were removed. */ () => {
    expect(screen.getByTestId("page")).toHaveTextContent("p:1|rows:0");
    expect(client.getQueryData(offset0Key)).toBeUndefined();
    expect(client.getQueryData(offset100Key)).toBeUndefined();
  });
});

it("hides an existing corpus page when a sibling dataset scope was refused before mount", async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const cachedKey = corpusTasksKey("alice", query);
  const refusedKey = corpusTasksKey("alice", { ...query, offset: 50 });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(cachedKey, makeCanonicalPage("private-cached-page"), { updatedAt: 1 });
  await expect(client.fetchQuery({
    queryKey: refusedKey,
    queryFn: /** Record a sibling scope refusal before any consumer subscribes. */ () =>
      Promise.reject(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403)),
  })).rejects.toThrow("403 Forbidden");
  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
    /** Hold the fresh authorization check without discarding the existing cached page. */ () => new Promise(() => {}),
  );

  /** Render the direct consumer's effective row visibility, not the cache's raw data. */
  function Probe() {
    const page = useCorpusTasks("alice", query);
    return <span data-testid="state">{page.data?.items[0]?.name ?? "hidden"}</span>;
  }

  render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
  expect(client.getQueryData(cachedKey)).toEqual(makeCanonicalPage("private-cached-page"));
  expect(screen.getByTestId("state")).toHaveTextContent("hidden");
});

it("protects direct useCorpusTasks consumers against provider revocation and shared 403 refusals", /** BenchmarkRunLauncher's direct useCorpusTasks call shares revocation reset and refusal masking with useCanonicalTaskPage. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  zeroMocks.canonicalPage.mockReturnValue(undefined);
  const uncountedKey = corpusTasksKey("alice", query);
  client.setQueryData(uncountedKey, makeCanonicalPage("stale-launcher-cache"));
  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockResolvedValueOnce(makeCanonicalPage("shared-authorized"))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("503 Service Unavailable", 503))
    .mockImplementation(/** Hold subsequent refetches open to assert refused/revoked rows stay hidden. */ () => new Promise(() => {}));

  /** Render canonical page alongside a direct useCorpusTasks consumer like BenchmarkRunLauncher. */
  function Probe({ showLauncher }: { readonly showLauncher: boolean }) {
    const canonical = useCanonicalTaskPage("alice", query, true, false);
    const launcher = useCorpusTasks("alice", query, showLauncher);
    return (
      <div>
        <span data-testid="canonical">{`rows:${canonical.data?.items.length ?? 0}|err:${canonical.error?.message ?? "none"}`}</span>
        <span data-testid="launcher">{`rows:${launcher.data?.items.length ?? 0}|err:${launcher.error?.message ?? "none"}`}</span>
      </div>
    );
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe showLauncher={false} />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial 200 populates counted corpus-tasks cache. */ () =>
    expect(screen.getByTestId("canonical")).toHaveTextContent("rows:1|err:none"),
  );

  await client.refetchQueries({ queryKey: corpusTasksKey("alice", { ...query, includeMemberCounts: true }) });
  await waitFor(/** Confirm 403 refusal is recorded on the counted Query instance. */ () =>
    expect(screen.getByTestId("canonical")).toHaveTextContent("rows:0|err:403 Forbidden"),
  );

  await client.refetchQueries({ queryKey: corpusTasksKey("alice", { ...query, includeMemberCounts: true }) });
  await waitFor(/** Confirm 503 keeps refusal active. */ () =>
    expect(screen.getByTestId("canonical")).toHaveTextContent("rows:0|err:503 Service Unavailable"),
  );

  // The uncounted launcher has a distinct cache entry in the refused dataset scope.
  rerender(
    <QueryClientProvider client={client}>
      <Probe showLauncher={true} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm enabling launcher starts a fresh refetch while hiding refused rows. */ () =>
    expect(fetchSpy).toHaveBeenCalledTimes(4),
  );
  expect(screen.getByTestId("launcher")).toHaveTextContent("rows:0");

  // Provider revocation cancels the pre-revocation fetch, wipes both cache variants, and starts a fresh fetch.
  zeroMocks.providerRevokedAt.mockReturnValue(Date.now());
  rerender(
    <QueryClientProvider client={client}>
      <Probe showLauncher={true} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm provider revocation cleared both cache variants and started a fresh fetch. */ () => {
    expect(client.getQueryData(corpusTasksKey("alice", { ...query, includeMemberCounts: true }))).toBeUndefined();
    expect(client.getQueryData(uncountedKey)).toBeUndefined();
    expect(fetchSpy).toHaveBeenCalledTimes(6);
  });
  expect(screen.getByTestId("launcher")).toHaveTextContent("rows:0");
});

it("keeps the old uncounted cache closed after the counted variant reauthorizes", async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const countedKey = corpusTasksKey("alice", { ...query, includeMemberCounts: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData(corpusTasksKey("alice", query), makeCanonicalPage("stale-uncounted"));
  zeroMocks.canonicalPage.mockReturnValue(undefined);
  let resolveLauncher!: (page: datasetApi.CorpusTaskPage) => void;
  const fetchPage = vi.spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockResolvedValueOnce(makeCanonicalPage("counted-first"))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockResolvedValueOnce(makeCanonicalPage("counted-fresh"))
    .mockImplementationOnce(() => new Promise(resolve => { resolveLauncher = resolve; }));

  /** Render counted and uncounted data independently, enabling the launcher later. */
  function Probe({ showLauncher }: { readonly showLauncher: boolean }) {
    const canonical = useCanonicalTaskPage("alice", query);
    const launcher = useCorpusTasks("alice", query, showLauncher);
    return <><span data-testid="counted">{canonical.data?.items[0]?.name ?? "hidden"}</span>
      <span data-testid="uncounted">{launcher.data?.items[0]?.name ?? "hidden"}</span></>;
  }
  const { rerender } = render(<QueryClientProvider client={client}><Probe showLauncher={false} /></QueryClientProvider>);
  await waitFor(() => expect(screen.getByTestId("counted")).toHaveTextContent("counted-first"));
  await client.refetchQueries({ queryKey: countedKey });
  await waitFor(() => expect(screen.getByTestId("counted")).toHaveTextContent("hidden"));
  await client.refetchQueries({ queryKey: countedKey });
  await waitFor(() => expect(screen.getByTestId("counted")).toHaveTextContent("counted-fresh"));
  rerender(<QueryClientProvider client={client}><Probe showLauncher={true} /></QueryClientProvider>);
  expect(screen.getByTestId("uncounted")).toHaveTextContent("hidden");
  await waitFor(() => expect(fetchPage).toHaveBeenCalledTimes(4));
  resolveLauncher(makeCanonicalPage("launcher-fresh"));
  await waitFor(() => expect(screen.getByTestId("uncounted")).toHaveTextContent("launcher-fresh"));
});

it("cancels a sibling GET begun before refusal and rejects its late page", /** A counted success cannot authorize a sibling's older in-flight response. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const countedKey = corpusTasksKey("alice", { ...query, includeMemberCounts: true });
  const uncountedKey = corpusTasksKey("alice", query);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  zeroMocks.canonicalPage.mockReturnValue(undefined);
  let oldSignal: AbortSignal | undefined;
  let resolveOld!: (page: datasetApi.CorpusTaskPage) => void;
  let countedCalls = 0;
  const fetchPage = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
    /** Hold the first uncounted GET past a counted refusal and recovery. */ (request, signal) => {
      if (request?.includeMemberCounts) {
        countedCalls += 1;
        return countedCalls === 2
          ? Promise.reject(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
          : Promise.resolve(makeCanonicalPage("counted-authorized"));
      }
      if (oldSignal === undefined) {
        oldSignal = signal;
        return new Promise(/** Keep the pre-refusal request open. */ resolve => { resolveOld = resolve; });
      }
      return Promise.resolve(makeCanonicalPage("launcher-fresh"));
    },
  );
  /** Render both active variants while the launcher's first request waits. */
  function Probe() {
    const canonical = useCanonicalTaskPage("alice", query);
    const launcher = useCorpusTasks("alice", query);
    return <><span data-testid="counted">{canonical.data?.items[0]?.name ?? "hidden"}</span>
      <span data-testid="uncounted">{launcher.data?.items[0]?.name ?? "hidden"}</span></>;
  }
  render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
  await waitFor(/** Both variants have started. */ () => expect(fetchPage).toHaveBeenCalledTimes(2));
  await client.refetchQueries({ queryKey: countedKey });
  expect(oldSignal?.aborted).toBe(true);
  await client.refetchQueries({ queryKey: countedKey });
  await act(/** A canceled promise resolving late must not replace its fenced generation. */ async () => {
    resolveOld(makeCanonicalPage("late-pre-refusal"));
  });
  expect(client.getQueryData(uncountedKey)).toBeUndefined();
  expect(screen.getByTestId("uncounted")).toHaveTextContent("hidden");
  await client.refetchQueries({ queryKey: uncountedKey });
  await waitFor(/** Only the sibling's new authorized GET releases its fence. */ () =>
    expect(screen.getByTestId("uncounted")).toHaveTextContent("launcher-fresh"));
  expect(fetchPage).toHaveBeenCalledTimes(5);
});

it("keeps placeholderData masked under provider-only revocation until a real post-revocation result settles", /** Provider revocation hides prior-page placeholderData on useCorpusTasks even after reset completes. */ async () => {
  const page1 = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const page2 = { datasetId: DATASET_ID, limit: 50, offset: 50 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  let resolvePage2!: (page: datasetApi.CorpusTaskPage) => void;
  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockResolvedValueOnce(makeCanonicalPage("page-1-authorized"))
    .mockImplementationOnce(
      /** Hold page-2 fetch open so placeholderData from page 1 would surface if unmasked. */
      () => new Promise((resolve) => { resolvePage2 = resolve; }),
    );

  zeroMocks.providerRevokedAt.mockReturnValue(Date.now());

  /** Render direct useCorpusTasks rows and pending state for the requested query. */
  function Probe({ query }: { readonly query: datasetApi.CorpusQuery }) {
    const rest = useCorpusTasks("alice", query, true);
    return (
      <span data-testid="state">{`pending:${rest.isPending}|placeholder:${rest.isPlaceholderData}|rows:${rest.data?.items.length ?? 0}|names:${rest.data?.items.map(/** Select name. */ (t) => t.name).join(",") ?? ""}`}</span>
    );
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe query={page1} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm page 1 settles with real post-revocation data. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("pending:false|placeholder:false|rows:1|names:page-1-authorized"),
  );

  // Switch to page 2 while providerRevokedAt is active: page 1 placeholderData must stay masked while pending.
  rerender(
    <QueryClientProvider client={client}>
      <Probe query={page2} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm page-2 REST fetch started. */ () => expect(fetchSpy).toHaveBeenCalledTimes(2));
  expect(screen.getByTestId("state")).toHaveTextContent("pending:true|placeholder:false|rows:0|names:");

  resolvePage2(makeCanonicalPage("page-2-authorized"));
  await waitFor(/** Confirm real page-2 response renders once settled. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("pending:false|placeholder:false|rows:1|names:page-2-authorized"),
  );
});

it("clears retainedZero when Zero goes absent during provider revocation so stale Zero rows neither leak nor strand fresh REST", /** Provider revocation with an absent replica clears retained Zero rows while pending and displays the recreated Query's first 200. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  // Populate cached REST members once so the initial Query has dataUpdateCount === 1.
  client.setQueryData(customBenchmarkKeys.members("alice", BENCHMARK_ID), makeCustomMemberPage("pre-zero-rest").items);

  zeroMocks.customList.mockReturnValue({
    items: [
      {
        benchmarkId: BENCHMARK_ID,
        ordinal: 1,
        taskId: "66666666-6666-4666-8666-666666666661",
        taskDigest: "sha256:zero",
        contributorId: "alice",
        org: "acme",
        name: "zero-retained-member",
        title: "Zero Retained Member",
        domain: null,
        category: null,
        difficulty: null,
        tags: [],
        appSlugs: [],
        primaryDomainKey: null,
        primaryCapabilityKey: null,
        visibility: "benchmark",
        provenance: "benchmark_reference",
        state: "accepted",
        version: 1,
        digest: "sha256:zero",
        forkedFromDigest: null,
        signedInRunCount: 0,
        signedInGradedTrialCount: 0,
        runReadiness: { runnable: true, admission: "accepted", reason: null },
        runKeys: [{ key: "user:alice" }],
        viewerCounts: [],
        forkFacts: null,
        createdAt: Date.parse("2026-12-01T00:00:00Z"),
      },
    ],
    partial: false,
  });

  let resolveFreshRest!: (page: customApi.CustomBenchmarkMemberPage) => void;
  const fetchSpy = vi.spyOn(customApi, "fetchCustomBenchmarkMembers").mockImplementationOnce(
    /** Hold post-revocation REST open to verify retainedZero is hidden while pending. */
    () => new Promise((resolve) => { resolveFreshRest = resolve; }),
  );

  /** Render custom benchmark members state across Zero and REST fallback transitions. */
  function Probe() {
    const members = useCustomBenchmarkMembers("alice", BENCHMARK_ID, true);
    return (
      <span data-testid="state">{`pending:${members.isPending}|fallbackPending:${members.restFallbackPending}|names:${members.data?.map(/** Select task name. */ (m) => m.task.name).join(",") ?? ""}`}</span>
    );
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("state")).toHaveTextContent("pending:false|fallbackPending:false|names:zero-retained-member");

  // Drop the replica and fire provider revocation: the fallback REST read is the only source left.
  zeroMocks.customList.mockReturnValue(undefined);
  zeroMocks.providerRevokedAt.mockReturnValue(Date.now());
  rerender(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm fresh post-revocation REST fetch started. */ () =>
    expect(fetchSpy).toHaveBeenCalledTimes(1),
  );
  expect(screen.getByTestId("state")).toHaveTextContent("pending:true|fallbackPending:false|names:");

  // Fresh 200 on the recreated Query (dataUpdateCount === 1) must render instead of stranding on retainedZero.
  resolveFreshRest(makeCustomMemberPage("fresh-post-revocation-rest"));
  await waitFor(/** Confirm fresh REST rows render immediately without stranding. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("pending:false|fallbackPending:false|names:fresh-post-revocation-rest"),
  );
});

it("suppresses refused previousQuery rows from useCorpusTasks placeholderData when switching pages or filters", /** Page or filter switches after a 403 or 403->503 never surface refused rows as placeholderData. */ async () => {
  const page1 = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const page2 = { datasetId: DATASET_ID, limit: 50, offset: 50 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockResolvedValueOnce(makeCanonicalPage("refused-page-1"))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("503 Service Unavailable", 503))
    .mockImplementationOnce(/** Keep page 2 pending so any refused placeholderData would surface. */ () => new Promise(() => {}));

  /** Render direct useCorpusTasks visibility for the requested page. */
  function Probe({ query }: { readonly query: datasetApi.CorpusQuery }) {
    const rest = useCorpusTasks("alice", query, true);
    return (
      <span data-testid="state">{`placeholder:${rest.isPlaceholderData}|rows:${rest.data?.items.length ?? 0}|names:${rest.data?.items.map(/** Select name. */ (t) => t.name).join(",") ?? ""}`}</span>
    );
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe query={page1} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm page 1 initially renders. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("placeholder:false|rows:1|names:refused-page-1"),
  );

  // Page 1 is refused with 403, then hits transient 503 while retaining pre-403 data in cache.
  await client.refetchQueries({ queryKey: corpusTasksKey("alice", page1) });
  await waitFor(/** Confirm 403 hides page 1 rows. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("placeholder:false|rows:0|names:"),
  );
  await client.refetchQueries({ queryKey: corpusTasksKey("alice", page1) });

  // Switching to page 2 while page 2 is pending must NOT carry refused page 1 rows via placeholderData.
  rerender(
    <QueryClientProvider client={client}>
      <Probe query={page2} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm page 2 request started. */ () => expect(fetchSpy).toHaveBeenCalledTimes(4));
  expect(screen.getByTestId("state")).toHaveTextContent("placeholder:false|rows:0|names:");
});

it("serializes and fences overlapping revocation sweeps so a superseded sweep cannot wipe a newer fresh fetch", /** When revokedAt=2000 supersedes an in-flight revokedAt=1000 sweep, only 2000 removes queries and fresh data survives. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData(corpusTasksKey("alice", query), makeCanonicalPage("pre-revoke-stale"));

  let releaseFirstCancel!: () => void;
  const originalCancel = client.cancelQueries.bind(client);
  let cancelCalls = 0;
  vi.spyOn(client, "cancelQueries").mockImplementation(
    /** Delay the first sweep's cancelQueries so a newer revocation boundary overlaps it. */
    (filters, options) => {
      cancelCalls += 1;
      if (cancelCalls === 1) {
        return new Promise<void>((resolve) => {
          releaseFirstCancel = /** Release the delayed first cancel. */ () => {
            void originalCancel(filters, options).then(resolve);
          };
        });
      }
      return originalCancel(filters, options);
    },
  );
  const removeSpy = vi.spyOn(client, "removeQueries");
  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockResolvedValue(makeCanonicalPage("post-2000-authorized"));

  /** Render direct useCorpusTasks state across overlapping revocation boundaries. */
  function Probe({ revokedAt }: { readonly revokedAt: number }) {
    const rest = useCorpusTasks("alice", query, true, 0, revokedAt);
    return (
      <span data-testid="state">{`pending:${rest.isPending}|names:${rest.data?.items.map(/** Select name. */ (t) => t.name).join(",") ?? ""}`}</span>
    );
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe revokedAt={1000} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm first sweep started cancelQueries. */ () => expect(cancelCalls).toBe(1));

  // A newer revocation boundary arrives before sweep 1000 finishes cancelling.
  rerender(
    <QueryClientProvider client={client}>
      <Probe revokedAt={2000} />
    </QueryClientProvider>,
  );

  // Release sweep 1000's cancelQueries; sweep 1000 must be fenced out while sweep 2000 completes cleanly once.
  releaseFirstCancel();

  await waitFor(/** Confirm post-2000 authorized rows settle and stay mounted. */ () =>
    expect(screen.getByTestId("state")).toHaveTextContent("pending:false|names:post-2000-authorized"),
  );
  expect(removeSpy).toHaveBeenCalledTimes(1);
  expect(fetchSpy).toHaveBeenCalledTimes(1);
  expect(client.getQueryData(corpusTasksKey("alice", query))).toMatchObject({
    items: [expect.objectContaining({ name: "post-2000-authorized" })],
  });
});

/** Answer one real read of *queryKey*: rows, or a refusal with *status*. */
async function answered(client: QueryClient, queryKey: readonly unknown[], status = 200) {
  await client.fetchQuery({ queryKey, staleTime: 0, retry: false, queryFn: /** Resolve or refuse. */ async () => {
    if (status !== 200) throw new customApi.CustomBenchmarkRequestError("Answered", status);
    return { rows: [queryKey.at(-1)] };
  } }).catch(/** A refusal is the answer. */ () => undefined);
}

it("applies a settings write denial to a cold read without creating absent queries or treating outages as denials", async () => {
  const client = new QueryClient();
  const queryKey = ["refinement-settings", "alice", "workflow", "mac"];
  const denied = new datasetApi.DatasetRequestError("Denied", 403);
  recordWriteRefusal(client, queryKey, denied);
  expect(client.getQueryState(queryKey)).toBeUndefined();

  let finish!: () => void;
  const held = new Promise<void>((resolve) => { finish = resolve; });
  const read = client.fetchQuery({ queryKey, queryFn: async () => {
    await held;
    return { workflow: [], lane: [] };
  } });
  for (const status of [422, 503]) {
    recordWriteRefusal(client, queryKey, new datasetApi.DatasetRequestError("Failed", status));
    expect(client.getQueryState(queryKey)?.fetchStatus).toBe("fetching");
    expect(keyRefusal(client, queryKey)).toBeUndefined();
  }
  recordWriteRefusal(client, queryKey, denied);
  finish();
  await expect(read).rejects.toThrow("CancelledError");
  client.removeQueries({ queryKey });
  expect(keyRefusal(client, queryKey)).toBe(denied);
  await client.fetchQuery({ queryKey, queryFn: () => ({ workflow: [], lane: [] }) });
  expect(keyRefusal(client, queryKey)).toBeUndefined();
});

it("persists an opt-in absent write refusal without creating a QueryCache entry and wakes useKeyRefusal until REST 200", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const queryKey = ["trace-folder", "alice", "wf-absent"];
  const denied = new datasetApi.DatasetRequestError("Denied", 403);

  /** Render the current refusal status from `useKeyRefusal`. */
  function Probe() {
    const refused = useKeyRefusal(queryKey);
    const status = refused instanceof datasetApi.DatasetRequestError ? refused.status : "ok";
    return <span data-testid="refusal">{String(status)}</span>;
  }

  const view = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("refusal")).toHaveTextContent("ok");

  act(() => {
    recordWriteRefusal(client, queryKey, denied, { persistWhenAbsent: true });
  });
  expect(client.getQueryState(queryKey)).toBeUndefined();
  expect(keyRefusal(client, queryKey)).toBe(denied);
  expect(screen.getByTestId("refusal")).toHaveTextContent("403");

  // Manual cache patch and subsequent 503 must not lift the opt-in refusal, including across remounts.
  act(() => {
    client.setQueryData(queryKey, { folder_id: "wf-absent" });
  });
  expect(keyRefusal(client, queryKey)).toBe(denied);
  expect(screen.getByTestId("refusal")).toHaveTextContent("403");

  await client.fetchQuery({
    queryKey,
    staleTime: 0,
    queryFn: async () => {
      throw new datasetApi.DatasetRequestError("Unavailable", 503);
    },
  }).catch(() => undefined);
  view.unmount();

  render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("refusal")).toHaveTextContent("403");

  // Only a real post-refusal REST 200 lifts the refusal and updates the subscriber.
  await act(async () => {
    await client.fetchQuery({ queryKey, staleTime: 0, queryFn: async () => ({ folder_id: "wf-absent" }) });
  });
  expect(keyRefusal(client, queryKey)).toBeUndefined();
  expect(screen.getByTestId("refusal")).toHaveTextContent("ok");
});

it("batches QueryCache refusal delivery with parent useQuery so child useKeyRefusal does not tear ahead of unmount", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const queryKey = ["trace-folder", "alice", "wf-batch"];
  let deny = false;
  let childRenderedRefusal = false;

  /** Child subscribing with `useKeyRefusal` inside a parent guarded by `useQuery`. */
  function Child() {
    const refused = useKeyRefusal(queryKey);
    if (refused) {
      childRenderedRefusal = true;
      return <p data-testid="child-refused">You don&apos;t have access to this workflow.</p>;
    }
    return <span data-testid="child-ok">mounted</span>;
  }

  /** Parent mirroring `WorkflowFolder`: gates child on `useQuery` error or `keyRefusal`. */
  function Parent() {
    const refused = keyRefusal(client, queryKey);
    const query = useQuery({
      queryKey,
      queryFn: async () => {
        if (deny) throw new datasetApi.DatasetRequestError("Forbidden", 403);
        return { folder_id: "wf-batch" };
      },
    });
    if (query.error || refused) {
      return <p data-testid="parent-refused">You don&apos;t have access to this workflow.</p>;
    }
    return query.data ? <Child /> : <span>loading</span>;
  }

  render(
    <QueryClientProvider client={client}>
      <Parent />
    </QueryClientProvider>,
  );
  expect(await screen.findByTestId("child-ok")).toBeInTheDocument();

  deny = true;
  void client.refetchQueries({ queryKey, exact: true });
  const notice = await screen.findByText("You don't have access to this workflow.");
  expect(notice).toBeInTheDocument();
  expect(notice).toHaveAttribute("data-testid", "parent-refused");
  expect(childRenderedRefusal).toBe(false);
});

it("keeps child useKeyRefusal hidden when an unrelated child state update fires before notifyManager flushes parent useQuery", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const queryKey = ["trace-folder", "alice", "wf-mid-tick"];
  let deny = false;
  let childRenderedRefusal = false;
  let bumpChild: (() => void) | null = null;

  /** Child whose own update can render between query rejection and notifyManager flush. */
  function Child() {
    const [, setTick] = useState(0);
    bumpChild = () => setTick((value) => value + 1);
    const refused = useKeyRefusal(queryKey);
    if (refused) {
      childRenderedRefusal = true;
      return <p data-testid="child-refused">You don&apos;t have access to this workflow.</p>;
    }
    return <span data-testid="child-ok">mounted</span>;
  }

  /** Parent mirroring `WorkflowFolder`: unmounts child once `useQuery` error flushes. */
  function Parent() {
    const refused = keyRefusal(client, queryKey);
    const query = useQuery({
      queryKey,
      queryFn: async () => {
        if (deny) throw new datasetApi.DatasetRequestError("Forbidden", 403);
        return { folder_id: "wf-mid-tick" };
      },
    });
    if (query.error || refused) {
      return <p data-testid="parent-refused">You don&apos;t have access to this workflow.</p>;
    }
    return query.data ? <Child /> : <span>loading</span>;
  }

  render(
    <QueryClientProvider client={client}>
      <Parent />
    </QueryClientProvider>,
  );
  expect(await screen.findByTestId("child-ok")).toBeInTheDocument();

  deny = true;
  const cached = client.getQueryCache().find({ queryKey, exact: true })!;
  act(() => {
    cached.setState({ status: "error", error: new datasetApi.DatasetRequestError("Forbidden", 403) });
    bumpChild?.();
  });
  const notice = await screen.findByText("You don't have access to this workflow.");
  expect(notice).toBeVisible();
  expect(notice).toHaveAttribute("data-testid", "parent-refused");
  expect(childRenderedRefusal).toBe(false);
});

it("keeps a second refusal pending when an earlier 403 -> 200 -> 403 callback flushes late", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  observeQueryCacheRefusals(client);
  const queryKey = ["trace-folder", "alice", "wf-stale-cb"];
  let bumpChild: (() => void) | null = null;

  /** Child reading `useKeyRefusal` whose snapshot must stay hidden until the second 403 flushes. */
  function Child() {
    const [, setTick] = useState(0);
    bumpChild = () => setTick((value) => value + 1);
    const refused = useKeyRefusal(queryKey);
    const status = refused instanceof customApi.CustomBenchmarkRequestError ? String(refused.status) : "ok";
    return <span data-testid="refusal">{status}</span>;
  }

  render(
    <QueryClientProvider client={client}>
      <Child />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("refusal")).toHaveTextContent("ok");

  const scheduled: (() => void)[] = [];
  const spy = vi.spyOn(notifyManager, "schedule").mockImplementation((cb) => {
    scheduled.push(cb);
  });
  try {
    // 1. First 403 schedules its own refusal-flush callback.
    await answered(client, queryKey, 403);
    const firstBatchEnd = scheduled.length;
    expect(firstBatchEnd).toBeGreaterThan(0);

    // 2. Intervening REST 200 clears the first refusal, then a second 403 arrives before flush.
    await answered(client, queryKey);
    await answered(client, queryKey, 403);

    // 3. Running only the first 403's stale callback must NOT clear the second 403's pending marker.
    act(() => {
      for (let idx = 0; idx < firstBatchEnd; idx += 1) scheduled[idx]!();
      bumpChild?.();
    });
    expect(screen.getByTestId("refusal")).toHaveTextContent("ok");

    // 4. Flushing the second 403's scheduled callback exposes the refusal cleanly.
    act(() => {
      for (let idx = firstBatchEnd; idx < scheduled.length; idx += 1) scheduled[idx]!();
    });
    expect(screen.getByTestId("refusal")).toHaveTextContent("403");
  } finally {
    spy.mockRestore();
  }
});

it("keeps a refused read and its scope refused through a cache write, until a read is answered", async () => {
  const client = new QueryClient();
  observeQueryCacheRefusals(client);
  const scope = ["refused-scope", "alice"], key = [...scope, "p1"];
  await answered(client, key, 403);
  client.setQueryData(key, { rows: ["written"] });
  expect(isQueryAccessRefused(client.getQueryCache().find({ queryKey: key }))).toBe(true);
  expect(isQueryScopeAccessRefused(client, { queryKey: scope })).toBe(true);

  await answered(client, key);
  expect(isQueryAccessRefused(client.getQueryCache().find({ queryKey: key }))).toBe(false);
  expect(isQueryScopeAccessRefused(client, { queryKey: scope })).toBe(false);
});

it("keeps a scope refused when its refusing read is collected, until nothing of it is cached", async () => {
  const client = new QueryClient();
  observeQueryCacheRefusals(client);
  const scope = ["collected-scope", "alice"], older = [...scope, "p1"], refusing = [...scope, "p2"];
  await answered(client, older);
  await answered(client, refusing, 404);
  client.removeQueries({ queryKey: refusing });
  expect(isQueryScopeAccessRefused(client, { queryKey: scope })).toBe(true);

  client.removeQueries({ queryKey: older });
  expect(isQueryScopeAccessRefused(client, { queryKey: scope })).toBe(false);
});

it("keeps staleTime=0 in useCorpusTasks after a 403 query is removed and manually re-seeded", async () => {
  // Use datasetId="" so datasetScopeRefused is false and only cachedRefused drives staleTime=0.
  const query = { datasetId: "", limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = corpusTasksKey("alice", query);
  const fetchSpy = vi
    .spyOn(datasetApi, "fetchCorpusTaskPage")
    .mockRejectedValueOnce(new customApi.CustomBenchmarkRequestError("403 Forbidden", 403))
    .mockResolvedValueOnce(makeCanonicalPage("fresh-after-removal"));

  /** Render useCorpusTasks with a long staleTime so recovery requires persistent refusal detection. */
  function Probe() {
    const rest = useCorpusTasks("alice", query, true, 60_000);
    return (
      <span data-testid="state">{`rows:${rest.data?.items.length ?? 0}|names:${rest.data?.items.map(/** Select task name. */ (t) => t.name).join(",") ?? ""}`}</span>
    );
  }

  const first = render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm initial 403 refusal settles. */ () => expect(fetchSpy).toHaveBeenCalledTimes(1));
  first.unmount();

  // Remove the refused query and manually seed fresh-stamped data before remounting with staleTime=60_000.
  client.removeQueries({ queryKey: key, exact: true });
  client.setQueryData(key, makeCanonicalPage("manual-stale-seed"), { updatedAt: Date.now() });

  render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  await waitFor(/** Persistent key refusal must force staleTime=0 and fetch fresh authorized rows. */ () => {
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("state")).toHaveTextContent("rows:1|names:fresh-after-removal");
  });
});
