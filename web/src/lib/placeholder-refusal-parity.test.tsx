import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { AnalyzeBoard } from "@/components/analyze-board/analyze-board";
import storedBoard from "@/components/analyze-board/fixtures/stored-board.json";
import * as analyzeBoardApi from "@/data/analyze-board";
import { CustomBenchmarkRequestError } from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import { useDatasetLeaderboard, useOwnTaskRows } from "@/data/hooks";
import * as issuesApi from "@/data/improvement-issues";
import { analyzeReportKey } from "@/lib/comparison-query-keys";
import {
  isQueryAccessRefused,
  observeQueryCacheRefusals,
  useZeroRevocationReset,
} from "@/lib/zero-revocation-gate";

vi.mock("@/lib/live-events", /** Stub live-event subscriptions for parity tests. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/live-events")>();
  return { ...actual, useLiveSubjects: /** No-op live subject subscription. */ () => {} };
});

vi.mock("@/components/analyze-board/echart", /** Stub EChart rendering for jsdom board tests. */ () => ({
  EChart: /** Render empty chart placeholder. */ () => <div data-testid="chart" />,
}));

vi.mock("@/lib/zero-reads", /** Keep Zero absent so REST board paths run deterministically. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...actual,
    useZeroBoardParts: /** Return absent replica so REST answers. */ () => undefined,
    useZeroReadClient: /** Return absent replica client. */ () => undefined,
    useZeroReadRevokedAt: /** Return no provider revocation by default. */ () => undefined,
  };
});

beforeEach(/** Reset mocks before each placeholder refusal parity test. */ () => {
  vi.restoreAllMocks();
});

afterEach(/** Unmount rendered trees after each test. */ () => {
  cleanup();
});

it("wakes both sibling hooks when a newer revocation boundary supersedes an older sweep in the same scope", /** Superseded hook X receives the newer sweep's completion so neither hook strands in resetting state. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const scope = {
    scopeKey: ["shared-scope", "alice", "bench-1"] as const,
    match: /** Match every key under the shared scope. */ (key: readonly unknown[]) =>
      key[0] === "shared-scope",
  };
  client.setQueryData(["shared-scope", "p1"], { ok: true });

  let releaseFirstCancel!: () => void;
  let releaseSecondCancel!: () => void;
  const originalCancel = client.cancelQueries.bind(client);
  let cancelCalls = 0;
  vi.spyOn(client, "cancelQueries").mockImplementation(
    /** Delay both sweeps so Hook X is superseded while in flight and Hook Y settles later. */
    (filters, options) => {
      cancelCalls += 1;
      if (cancelCalls === 1) {
        return new Promise<void>((resolve) => {
          releaseFirstCancel = /** Release sweep 1000 cancel. */ () => {
            void originalCancel(filters, options).then(resolve);
          };
        });
      }
      if (cancelCalls === 2) {
        return new Promise<void>((resolve) => {
          releaseSecondCancel = /** Release sweep 2000 cancel. */ () => {
            void originalCancel(filters, options).then(resolve);
          };
        });
      }
      return originalCancel(filters, options);
    },
  );

  /** Render both sibling hooks sharing the same reset scope with different revocation timestamps. */
  function Probe({ secondRevokedAt }: { readonly secondRevokedAt: number | undefined }) {
    const resettingX = useZeroRevocationReset(["shared-scope", "p1"], 1000, scope);
    const resettingY = useZeroRevocationReset(["shared-scope", "p2"], secondRevokedAt, scope);
    return <span data-testid="reset">{`x:${resettingX}|y:${resettingY}`}</span>;
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe secondRevokedAt={undefined} />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for Hook X's sweep 1000 to start. */ () => expect(cancelCalls).toBe(1));
  expect(screen.getByTestId("reset")).toHaveTextContent("x:true|y:false");

  // Hook Y enters with a newer revocation boundary 2000 while sweep 1000 is still in flight.
  rerender(
    <QueryClientProvider client={client}>
      <Probe secondRevokedAt={2000} />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("reset")).toHaveTextContent("x:true|y:true");

  // Sweep 1000's cancel completes while sweep 2000 is still running; neither should clear prematurely.
  releaseFirstCancel();
  await waitFor(/** Wait for sweep 2000 to enter its own cancelQueries. */ () => expect(cancelCalls).toBe(2));
  expect(screen.getByTestId("reset")).toHaveTextContent("x:true|y:true");

  // Once sweep 2000 finishes, BOTH Hook X and Hook Y must settle to resetting=false.
  releaseSecondCancel();
  await waitFor(/** Confirm both sibling hooks exit resetting together. */ () =>
    expect(screen.getByTestId("reset")).toHaveTextContent("x:false|y:false"),
  );
});

it("persists 403 refusals across 503 retries for improvementIssuesQuery via observeQueryCacheRefusals", /** QueryCache refusal tracking stops 403->503 issues from leaking as placeholderData on key change. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const stop = observeQueryCacheRefusals(client);
  const source = { kind: "custom" as const, id: "bench-1" };
  const fetchSpy = vi
    .spyOn(datasetApi, "datasetJson")
    .mockResolvedValueOnce([{
      issue_id: "iss-1",
      state: "open",
      tasks: ["t1"],
      where: "w",
      change: "c",
      expect: "e",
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
    .mockRejectedValueOnce(new CustomBenchmarkRequestError("Forbidden", 403))
    .mockRejectedValueOnce(new CustomBenchmarkRequestError("Unavailable", 503))
    .mockImplementationOnce(/** Hold next reports-key read open so any leaked placeholderData surfaces. */ () => new Promise(() => {}));

  /** Render improvement issues query state for a given reports key. */
  function Probe({ reports }: { readonly reports: string }) {
    const q = useQuery(issuesApi.issuesQuery("alice", source, reports));
    return <span data-testid="issues">{`placeholder:${q.isPlaceholderData}|count:${q.data?.length ?? 0}`}</span>;
  }

  try {
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <Probe reports="r1" />
      </QueryClientProvider>,
    );
    await waitFor(/** Confirm initial issues load. */ () =>
      expect(screen.getByTestId("issues")).toHaveTextContent("placeholder:false|count:1"),
    );

    // Refetch hits 403 then 503: QueryCache observer remembers the 403 refusal on that Query instance.
    await client.refetchQueries({ queryKey: ["improvement-issues", "alice", "custom:bench-1", "r1"] });
    await client.refetchQueries({ queryKey: ["improvement-issues", "alice", "custom:bench-1", "r1"] });

    // Moving the reports key must NOT carry the refused issues via placeholderData.
    rerender(
      <QueryClientProvider client={client}>
        <Probe reports="r2" />
      </QueryClientProvider>,
    );
    await waitFor(/** Confirm second reports key started fetching. */ () => expect(fetchSpy).toHaveBeenCalledTimes(4));
    expect(screen.getByTestId("issues")).toHaveTextContent("placeholder:false|count:0");
  } finally {
    stop();
  }
});

it("clears kept board state on 403 so a later computed_at change never redraws a refused AnalyzeBoard", /** AnalyzeBoard drops kept state on 403 refusal instead of falling back to it when computed_at advances. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const source: analyzeBoardApi.BoardSource = { kind: "dataset", id: "ds-1", groupId: "g-1", partitionId: "" };
  type BoardRead = Awaited<ReturnType<typeof analyzeBoardApi.fetchAnalyzeBoard>>;
  type BoardStatus = Awaited<ReturnType<typeof analyzeBoardApi.fetchAnalyzeBoardStatus>>;
  const boardRead: BoardRead = {
    board_id: "b-1",
    judge_board_id: null,
    computed_at: "2026-12-01T00:00:00Z",
    scores_updating: false,
    scores_stale: false,
    board: storedBoard as unknown as BoardRead["board"],
    judge: null,
  };

  let statusIndex = 0;
  const statuses: BoardStatus[] = [
    {
      board_id: "b-1",
      judge_board_id: null,
      computed_at: "2026-12-01T00:00:00Z",
      scores_updating: false,
      scores_stale: false,
      regrades: { regraded: 0, graded: 0 },
      replicated: false,
      building: false,
    },
    {
      board_id: "b-1",
      judge_board_id: null,
      computed_at: "2026-12-01T00:05:00Z",
      scores_updating: false,
      scores_stale: false,
      regrades: { regraded: 0, graded: 0 },
      replicated: false,
      building: false,
    },
  ];
  vi.spyOn(analyzeBoardApi, "fetchAnalyzeBoardStatus").mockImplementation(
    /** Return advancing computed_at snapshots. */ async () => statuses[Math.min(statusIndex, statuses.length - 1)],
  );
  const boardSpy = vi
    .spyOn(analyzeBoardApi, "fetchAnalyzeBoard")
    .mockResolvedValueOnce(boardRead)
    .mockRejectedValueOnce(new datasetApi.DatasetRequestError("Forbidden", 403))
    .mockImplementationOnce(/** Hold post-computed_at board read pending so leaked kept state would draw. */ () => new Promise(() => {}));

  render(
    <QueryClientProvider client={client}>
      <AnalyzeBoard
        source={source}
        userId="alice"
        selected={[`row:${storedBoard.configurations[0].id}`]}
        select={/** No-op selection callback. */ () => {}}
        limit={10}
      />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm initial board rendered. */ () =>
    expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy(),
  );

  // Refetch hits 403: kept state must clear immediately and alert must render.
  await client.refetchQueries({ predicate: /** Match board read query. */ (q) => q.queryKey.at(-1) === "2026-12-01T00:00:00Z" });
  await waitFor(/** Confirm 403 alert renders. */ () => expect(screen.getByRole("alert")).toHaveTextContent(/Forbidden/i));

  // Status advances computed_at: new rest key is pending with error=null and must NOT redraw kept board.
  statusIndex = 1;
  await client.refetchQueries({ predicate: /** Match board status query. */ (q) => q.queryKey.includes("status") });
  await waitFor(/** Confirm new board fetch started for the new computed_at. */ () => expect(boardSpy).toHaveBeenCalledTimes(3));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
});

it("suppresses all older cached Analyze reports when any matching report entry for the run was refused", /** Picking C after Pick B was 403-refused returns undefined instead of falling back to Pick A. */ () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const stop = observeQueryCacheRefusals(client);
  try {
    const keyA = analyzeReportKey("alice", "run-1", "ws", { picked: "pick-a", trialIds: "t1", freshAfter: 0, comparisonScope: "s" });
    const keyB = analyzeReportKey("alice", "run-1", "ws", { picked: "pick-b", trialIds: "t1", freshAfter: 0, comparisonScope: "s" });
    client.setQueryData(keyA, { ready: { analysisId: "a1" } });
    client.setQueryData(keyB, { ready: { analysisId: "b1" } });
    // Refuse Pick B with 403, then overwrite with 503.
    const queryB = client.getQueryCache().find({ queryKey: keyB, exact: true })!;
    queryB.setState({ status: "error", error: new CustomBenchmarkRequestError("Forbidden", 403) });
    queryB.setState({ status: "error", error: new CustomBenchmarkRequestError("Unavailable", 503) });

    const prefix = analyzeReportKey("alice", "run-1", "ws", { trialIds: "t1", freshAfter: 0, comparisonScope: "s" });
    const entries = client.getQueryCache().findAll({ queryKey: prefix });
    expect(entries).toHaveLength(2);
    expect(entries.some(/** Detect refusal across any pick entry. */ (entry) => isQueryAccessRefused(entry))).toBe(true);
  } finally {
    stop();
  }
});

it("suppresses refused previousQuery rows in useOwnTaskRows and useDatasetLeaderboard progress placeholderData", /** Own tasks and dataset leaderboard progress both drop refused previousQuery placeholders on page change. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const ownSpy = vi
    .spyOn(datasetApi, "fetchOwnTaskPage")
    .mockResolvedValueOnce({ items: [{ id: "t1", org: "acme", name: "own-1", title: "Own 1", domain: null, category: null, difficulty: null, state: "accepted", version: 1, digest: "d1", tags: [], appSlugs: [], createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private", isFork: false, sourceBenchmark: null, forkOrigin: null }], total: 2, limit: 1, offset: 0 })
    .mockRejectedValueOnce(new datasetApi.DatasetRequestError("Forbidden", 403))
    .mockImplementationOnce(/** Hold offset 1 open to assert refused offset 0 is not used as placeholder. */ () => new Promise(() => {}));

  vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValueOnce({
    items: [],
    total: 0,
    limit: 25,
    offset: 0,
    building: false,
    nearestIncompleteRound: null,
    incompleteRoundTotal: 1,
    incompleteRoundOffset: 0,
  } as unknown as datasetApi.DatasetLeaderboardPage);
  const lbSpy = vi
    .spyOn(datasetApi, "fetchDatasetLeaderboard")
    .mockResolvedValueOnce({ items: [], total: 0, limit: 25, offset: 0, building: false, nearestIncompleteRound: { label: "P1" }, incompleteRoundTotal: 1, incompleteRoundOffset: 0 } as unknown as datasetApi.DatasetLeaderboardPage)
    .mockRejectedValueOnce(new datasetApi.DatasetRequestError("Forbidden", 403))
    .mockImplementationOnce(/** Hold held-round progress open to assert refused page is not kept as placeholder. */ () => new Promise(() => {}));

  /** Render own-task rows and dataset leaderboard progress placeholder flags. */
  function Probe({ offset, heldRound }: { readonly offset: number; readonly heldRound?: datasetApi.DatasetLeaderboardQuery["heldRound"] }) {
    const own = useOwnTaskRows("alice", offset, 1, { provenance: "contributed" });
    const lb = useDatasetLeaderboard("ds-1", "alice", true, heldRound ? { heldRound } : {}, true);
    return (
      <div>
        <span data-testid="own">{`placeholder:${own.isPlaceholderData}|count:${own.data?.items.length ?? 0}`}</span>
        <span data-testid="lb">{`placeholder:${lb.progressPlaceholder}|hasRound:${lb.data?.nearestIncompleteRound ? "yes" : "no"}`}</span>
      </div>
    );
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe offset={0} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm own tasks and progress round loaded initially. */ () => {
    expect(screen.getByTestId("own")).toHaveTextContent("placeholder:false|count:1");
    expect(screen.getByTestId("lb")).toHaveTextContent("placeholder:false|hasRound:yes");
  });
  await client.refetchQueries({ predicate: /** Refetch own tasks and progress with 403. */ (q) => q.queryKey[0] === "tasks" || q.queryKey.includes("progress") });
  await waitFor(/** Confirm both 403 refetches completed. */ () => {
    expect(ownSpy).toHaveBeenCalledTimes(2);
    expect(lbSpy).toHaveBeenCalledTimes(2);
  });

  rerender(
    <QueryClientProvider client={client}>
      <Probe offset={1} heldRound={{ config_digest: "sha256:a", round_pool: "default", round_number: 2 }} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm both shifted queries started fetching. */ () => {
    expect(ownSpy).toHaveBeenCalledTimes(3);
    expect(lbSpy).toHaveBeenCalledTimes(3);
  });
  expect(screen.getByTestId("own")).toHaveTextContent("placeholder:false|count:0");
  expect(screen.getByTestId("lb")).toHaveTextContent("placeholder:false|hasRound:no");
});
