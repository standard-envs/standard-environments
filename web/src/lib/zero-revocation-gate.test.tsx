import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useRefinementEvalMembers } from "@/components/task-qa/refinement-eval-members";
import { useCanonicalTaskPage } from "@/data/canonical-task-page";
import { corpusTasksKey } from "@/data/corpus-task-hooks";
import { useCustomBenchmarkMembers } from "@/data/custom-benchmark-members-hooks";
import * as customApi from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";

const zeroMocks = vi.hoisted(/** Create hoisted Zero member mocks for revocation gate tests. */ () => ({
  canonicalPage: vi.fn(),
  customList: vi.fn(),
  customPage: vi.fn(),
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
});

afterEach(/** Unmount rendered trees after each test. */ () => {
  cleanup();
});

it("masks cached canonical REST page rows on Zero revocation until a fresh REST read confirms access", /** Canonical member pages use the shared revocation gate to hide cached REST rows on revoke and 403. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const stalePage = makeCanonicalPage("stale-canonical-task");
  client.setQueryData(corpusTasksKey("alice", query), stalePage);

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
  vi.spyOn(datasetApi, "fetchBenchmarkTaskCounts").mockResolvedValue([
    { taskId: stalePage.items[0].id, runCount: 0, gradedTrialCount: 0 },
  ]);
  fetchSpy.mockResolvedValue(makeCanonicalPage("fresh-canonical-task"));
  await client.refetchQueries({ queryKey: corpusTasksKey("alice", query) });
  await waitFor(/** Confirm fresh authorized rows render after 200. */ () => expect(screen.getByTestId("state")).toHaveTextContent("rows:fresh-canonical-task"));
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
  vi.spyOn(datasetApi, "fetchBenchmarkTaskCounts").mockResolvedValue([
    { taskId: "44444444-4444-4444-8444-444444444441", runCount: 0, gradedTrialCount: 0 },
  ]);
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
  client.setQueryData(corpusTasksKey("alice", query), makeCanonicalPage("stale-before-revoke"));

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
  expect(client.getQueryData(corpusTasksKey("alice", query))).toBeUndefined();
});
