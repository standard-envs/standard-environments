import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useCanonicalTaskPage } from "@/data/canonical-task-page";
import { corpusTasksKey } from "@/data/corpus-task-hooks";
import * as datasetApi from "@/data/dataset-client";

const zeroMocks = vi.hoisted(/** Create hoisted Zero canonical member page mock. */ () => ({
  canonicalPage: vi.fn(),
}));

vi.mock("@/lib/live-events", /** Stub live-event subscriptions for unit tests. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/live-events")>();
  return {
    ...actual,
    useLiveSubjects: /** No-op live subject subscription. */ () => {},
  };
});

vi.mock("@/lib/zero-reads", /** Mock canonical Zero member page hook for revocation parity tests. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...actual,
    useZeroCanonicalMemberPage: /** Forward canonical page query to the hoisted mock. */ (
      ...args: unknown[]
    ) => zeroMocks.canonicalPage(...args),
  };
});

const DATASET_ID = "33333333-3333-4333-8333-333333333333";

beforeEach(/** Reset mocks before each canonical revocation parity test. */ () => {
  vi.restoreAllMocks();
  zeroMocks.canonicalPage.mockReset();
});

afterEach(/** Unmount rendered trees after each test. */ () => {
  cleanup();
});

it("masks cached canonical REST page rows on Zero revocation until a fresh REST read confirms access", /** Canonical member pages use the shared revocation gate to hide cached REST rows on revoke and 403. */ async () => {
  const query = { datasetId: DATASET_ID, limit: 50, offset: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const stalePage: datasetApi.CorpusTaskPage = {
    items: [
      {
        id: "44444444-4444-4444-8444-444444444441",
        org: "acme",
        name: "stale-canonical-task",
        title: "Stale Canonical Task",
        domain: null,
        category: null,
        difficulty: null,
        state: "accepted",
        version: 1,
        digest: "sha256:stale",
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
  fetchSpy.mockResolvedValue({ ...stalePage, items: [{ ...stalePage.items[0], name: "fresh-canonical-task" }] });
  await client.refetchQueries({ queryKey: corpusTasksKey("alice", query) });
  await waitFor(/** Confirm fresh authorized rows render after 200. */ () => expect(screen.getByTestId("state")).toHaveTextContent("rows:fresh-canonical-task"));
});
