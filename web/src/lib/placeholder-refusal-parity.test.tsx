import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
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
  isQueryScopeAccessRefused,
  maskRefusedQueryResult,
  observeQueryCacheRefusals,
  useQueryScopeAccessRefused,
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

  /** Render Hook X in its own child so Hook Y's updates cannot re-render it. */
  function HookX() {
    const resettingX = useZeroRevocationReset(["shared-scope", "p1"], 1000, scope);
    return <span data-testid="reset-x">{`x:${resettingX}`}</span>;
  }

  /** Render Hook Y in its own child with an optional newer revocation boundary. */
  function HookY({ secondRevokedAt }: { readonly secondRevokedAt: number | undefined }) {
    const resettingY = useZeroRevocationReset(["shared-scope", "p2"], secondRevokedAt, scope);
    return <span data-testid="reset-y">{`y:${resettingY}`}</span>;
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <HookX />
      <HookY secondRevokedAt={undefined} />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for Hook X's sweep 1000 to start. */ () => expect(cancelCalls).toBe(1));
  expect(screen.getByTestId("reset-x")).toHaveTextContent("x:true");
  expect(screen.getByTestId("reset-y")).toHaveTextContent("y:false");

  // Hook Y enters with a newer revocation boundary 2000 while sweep 1000 is still in flight.
  rerender(
    <QueryClientProvider client={client}>
      <HookX />
      <HookY secondRevokedAt={2000} />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("reset-x")).toHaveTextContent("x:true");
  expect(screen.getByTestId("reset-y")).toHaveTextContent("y:true");

  // Sweep 1000's cancel completes while sweep 2000 is still running; neither child should clear prematurely.
  releaseFirstCancel();
  await waitFor(/** Wait for sweep 2000 to enter its own cancelQueries. */ () => expect(cancelCalls).toBe(2));
  expect(screen.getByTestId("reset-x")).toHaveTextContent("x:true");
  expect(screen.getByTestId("reset-y")).toHaveTextContent("y:true");

  // Once sweep 2000 finishes, BOTH HookX and HookY must independently re-render to resetting=false.
  releaseSecondCancel();
  await waitFor(/** Confirm both independent child hooks exit resetting. */ () => {
    expect(screen.getByTestId("reset-x")).toHaveTextContent("x:false");
    expect(screen.getByTestId("reset-y")).toHaveTextContent("y:false");
  });
});

it("joins a superseding sweep when an older sweep rejects and handles latest-sweep rejection cleanly", /** Rejected superseded sweep wakes Hook X via the newer sweep; rejected latest sweep stays closed without unhandled rejections. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const scope = {
    scopeKey: ["reject-scope", "alice", "bench-1"] as const,
    match: /** Match every key under the rejection-test scope. */ (key: readonly unknown[]) =>
      key[0] === "reject-scope",
  };
  let rejectFirstCancel!: (err: Error) => void;
  const originalCancel = client.cancelQueries.bind(client);
  let cancelCalls = 0;
  vi.spyOn(client, "cancelQueries").mockImplementation(
    /** Reject sweep 1000 once superseded so Hook X must join sweep 2000. */
    (filters, options) => {
      cancelCalls += 1;
      if (cancelCalls === 1) {
        return new Promise<void>((_resolve, reject) => {
          rejectFirstCancel = reject;
        });
      }
      return originalCancel(filters, options);
    },
  );

  /** Render Hook X in its own child so only its own promise completion can re-render it. */
  function HookX() {
    const resettingX = useZeroRevocationReset(["reject-scope", "p1"], 1000, scope);
    return <span data-testid="rej-x">{`x:${resettingX}`}</span>;
  }

  /** Render Hook Y with an optional superseding boundary. */
  function HookY({ secondRevokedAt }: { readonly secondRevokedAt: number | undefined }) {
    const resettingY = useZeroRevocationReset(["reject-scope", "p2"], secondRevokedAt, scope);
    return <span data-testid="rej-y">{`y:${resettingY}`}</span>;
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <HookX />
      <HookY secondRevokedAt={undefined} />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for sweep 1000 to start. */ () => expect(cancelCalls).toBe(1));

  // Supersede with 2000 while 1000 is still in flight, then reject sweep 1000.
  rerender(
    <QueryClientProvider client={client}>
      <HookX />
      <HookY secondRevokedAt={2000} />
    </QueryClientProvider>,
  );
  rejectFirstCancel(new Error("cancel failed"));

  // Hook X must follow sweep 2000's completion and settle to resetting=false without throwing.
  await waitFor(/** Confirm both children settle once superseding sweep 2000 completes. */ () => {
    expect(screen.getByTestId("rej-x")).toHaveTextContent("x:false");
    expect(screen.getByTestId("rej-y")).toHaveTextContent("y:false");
  });

  // A transient latest-sweep failure automatically retries once and recovers; persistent failure stays closed.
  const transientScope = {
    scopeKey: ["reject-transient", "alice", "bench-1"] as const,
    match: /** Match keys under the transient-rejection scope. */ (key: readonly unknown[]) =>
      key[0] === "reject-transient",
  };
  let rejectTransient!: (err: Error) => void;
  vi.spyOn(client, "cancelQueries").mockImplementationOnce(
    /** Reject first attempt transiently so bounded retry recovers on the second attempt. */
    () =>
      new Promise<void>((_resolve, reject) => {
        rejectTransient = reject;
      }),
  );
  /** Render a single hook whose latest sweep fails transiently once then succeeds on retry. */
  function TransientHook() {
    const resetting = useZeroRevocationReset(["reject-transient", "p1"], 2500, transientScope);
    return <span data-testid="rej-transient">{`transient:${resetting}`}</span>;
  }
  render(
    <QueryClientProvider client={client}>
      <TransientHook />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for transient cancelQueries attempt to start. */ () => expect(rejectTransient).toBeDefined());
  await act(/** Reject attempt 0 and allow bounded retry to succeed. */ async () => {
    rejectTransient(new Error("transient cancel failed"));
    await Promise.resolve();
  });
  await waitFor(/** Confirm bounded retry recovers to resetting=false. */ () =>
    expect(screen.getByTestId("rej-transient")).toHaveTextContent("transient:false"),
  );

  // If both initial attempt and bounded retry reject, the gate stays safely closed without looping.
  const latestScope = {
    scopeKey: ["reject-latest", "alice", "bench-1"] as const,
    match: /** Match keys under the latest-rejection scope. */ (key: readonly unknown[]) =>
      key[0] === "reject-latest",
  };
  let rejectLatest1!: (err: Error) => void;
  let rejectLatest2!: (err: Error) => void;
  const cancelSpy = vi
    .spyOn(client, "cancelQueries")
    .mockImplementationOnce(
      /** Reject initial latest-sweep attempt. */ () =>
        new Promise<void>((_resolve, reject) => {
          rejectLatest1 = reject;
        }),
    )
    .mockImplementationOnce(
      /** Reject bounded retry attempt too. */ () =>
        new Promise<void>((_resolve, reject) => {
          rejectLatest2 = reject;
        }),
    );
  let latestRenders = 0;
  /** Render a single hook whose latest sweep persistently rejects. */
  function LatestHook() {
    latestRenders += 1;
    const resetting = useZeroRevocationReset(["reject-latest", "p1"], 3000, latestScope);
    return <span data-testid="rej-latest">{`latest:${resetting}`}</span>;
  }
  render(
    <QueryClientProvider client={client}>
      <LatestHook />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for initial latest-sweep attempt. */ () => expect(rejectLatest1).toBeDefined());
  await act(/** Reject attempt 0 to trigger attempt 1. */ async () => {
    rejectLatest1(new Error("latest cancel failed 1"));
    await Promise.resolve();
  });
  await waitFor(/** Wait for bounded retry attempt 1 to start. */ () => expect(rejectLatest2).toBeDefined());
  const rendersBeforeFinalReject = latestRenders;
  await act(/** Reject attempt 1 and flush the hook's post-rejection tick. */ async () => {
    rejectLatest2(new Error("latest cancel failed 2"));
    await Promise.resolve();
  });
  await waitFor(/** Confirm post-rejection tick ran while staying closed with no further retries. */ () => {
    expect(latestRenders).toBeGreaterThan(rendersBeforeFinalReject);
    expect(screen.getByTestId("rej-latest")).toHaveTextContent("latest:true");
  });
  expect(cancelSpy).toHaveBeenCalled();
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
    const q = useQuery(issuesApi.issuesQuery("alice", source, reports, client));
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

it("keeps AnalyzeBoard hidden after 403 even when a subsequent 503 replaces the current error", /** Persisted QueryCache refusal prevents a 503 retry from redrawing a refused board. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0, staleTime: 30_000 } } });
  const source: analyzeBoardApi.BoardSource = { kind: "dataset", id: "ds-2", groupId: "g-1", partitionId: "" };
  type BoardRead = Awaited<ReturnType<typeof analyzeBoardApi.fetchAnalyzeBoard>>;
  type BoardStatus = Awaited<ReturnType<typeof analyzeBoardApi.fetchAnalyzeBoardStatus>>;
  const boardRead: BoardRead = {
    board_id: "b-2",
    judge_board_id: null,
    computed_at: "2026-12-01T00:00:00Z",
    scores_updating: false,
    scores_stale: false,
    board: storedBoard as unknown as BoardRead["board"],
    judge: null,
  };
  const statusSnapshot: BoardStatus = {
    board_id: "b-2",
    judge_board_id: null,
    computed_at: "2026-12-01T00:00:00Z",
    scores_updating: false,
    scores_stale: false,
    regrades: { regraded: 0, graded: 0 },
    replicated: false,
    building: false,
  };
  vi.spyOn(analyzeBoardApi, "fetchAnalyzeBoardStatus").mockResolvedValue(statusSnapshot);
  const boardSpy = vi
    .spyOn(analyzeBoardApi, "fetchAnalyzeBoard")
    .mockResolvedValueOnce(boardRead)
    .mockRejectedValueOnce(new datasetApi.DatasetRequestError("Forbidden", 403))
    .mockRejectedValueOnce(new datasetApi.DatasetRequestError("Unavailable", 503))
    .mockRejectedValueOnce(new datasetApi.DatasetRequestError("Unavailable", 503));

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

  // Refetch hits 403 then 503 (boardRetry retries 503 once): board must stay hidden, never redrawn.
  await client.refetchQueries({ predicate: /** Match board read query. */ (q) => q.queryKey.at(-1) === "2026-12-01T00:00:00Z" });
  await waitFor(/** Confirm 403 hid the board. */ () =>
    expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull(),
  );
  await client.refetchQueries({ predicate: /** Match board read query for 503 retry. */ (q) => q.queryKey.at(-1) === "2026-12-01T00:00:00Z" });
  await waitFor(/** Confirm 503 retry completed. */ () => expect(boardSpy.mock.calls.length).toBeGreaterThanOrEqual(3));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
});

it("clears AnalyzeBoard kept state immediately when an in-flight older revision returns 403 after switching revisions", /** A 403 landing on a prior revision key must clear board-wide kept state instead of keeping the old board drawn. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0, staleTime: 30_000 } } });
  const source: analyzeBoardApi.BoardSource = { kind: "dataset", id: "ds-3", groupId: "g-1", partitionId: "" };
  type BoardRead = Awaited<ReturnType<typeof analyzeBoardApi.fetchAnalyzeBoard>>;
  type BoardStatus = Awaited<ReturnType<typeof analyzeBoardApi.fetchAnalyzeBoardStatus>>;
  const boardRead: BoardRead = {
    board_id: "b-3",
    judge_board_id: null,
    computed_at: "2026-12-01T00:00:00Z",
    scores_updating: false,
    scores_stale: false,
    board: storedBoard as unknown as BoardRead["board"],
    judge: null,
  };
  const statusSnapshot: BoardStatus = {
    board_id: "b-3",
    judge_board_id: null,
    computed_at: "2026-12-01T00:00:00Z",
    scores_updating: false,
    scores_stale: false,
    regrades: { regraded: 0, graded: 0 },
    replicated: false,
    building: false,
  };
  let rejectRev1Status!: (error: Error) => void;
  vi.spyOn(analyzeBoardApi, "fetchAnalyzeBoardStatus")
    .mockResolvedValueOnce(statusSnapshot)
    .mockImplementationOnce(/** Hold rev 1 refetch open until after switching to rev 2. */ () =>
      new Promise<BoardStatus>((_resolve, reject) => {
        rejectRev1Status = reject;
      }),
    )
    .mockImplementationOnce(/** Keep rev 2 status pending so leaked kept state would stay drawn. */ () => new Promise(() => {}));
  vi.spyOn(analyzeBoardApi, "fetchAnalyzeBoard")
    .mockResolvedValueOnce(boardRead)
    .mockImplementationOnce(/** Keep rev 2 board read pending so leaked kept state stays visible. */ () => new Promise(() => {}));

  // Keep a second observer on rev 1 (as BenchmarkAnalyze does) so rev 1's fetch is not cancelled on key switch.
  /** Sibling status observer that keeps the rev 1 status read active while AnalyzeBoard moves to rev 2. */
  function SiblingStatus() {
    useQuery({
      queryKey: [...analyzeBoardApi.analyzeBoardKey("alice", source.id), ...analyzeBoardApi.boardSourceKey(source), 1, "status", null, null],
      queryFn: /** Return the rev 1 status read. */ ({ signal }) => analyzeBoardApi.fetchAnalyzeBoardStatus(source, signal),
      retry: false,
    });
    return null;
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <SiblingStatus />
      <AnalyzeBoard
        source={source}
        revision={1}
        userId="alice"
        selected={[`row:${storedBoard.configurations[0].id}`]}
        select={/** No-op selection callback. */ () => {}}
        limit={10}
      />
    </QueryClientProvider>,
  );

  await waitFor(/** Confirm rev 1 board rendered and populated kept state. */ () =>
    expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy(),
  );

  // Start a rev 1 status refetch, then switch AnalyzeBoard to rev 2 while rev 1 is still in flight.
  const rev1Refetch = client.refetchQueries({
    predicate: /** Match rev 1 status query. */ (q) => q.queryKey.includes("status") && q.queryKey.includes(1),
  });
  rerender(
    <QueryClientProvider client={client}>
      <SiblingStatus />
      <AnalyzeBoard
        source={source}
        revision={2}
        userId="alice"
        selected={[`row:${storedBoard.configurations[0].id}`]}
        select={/** No-op selection callback. */ () => {}}
        limit={10}
      />
    </QueryClientProvider>,
  );

  // Now the in-flight rev 1 status read returns 403: board-wide kept state must clear immediately.
  rejectRev1Status(new datasetApi.DatasetRequestError("Forbidden", 403));
  await rev1Refetch;
  await waitFor(/** Confirm sibling-revision 403 clears kept board even while rev 2 is pending. */ () =>
    expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull(),
  );
});

it("suppresses all older cached Analyze reports when any matching report entry for the run was refused", /** Picking C after Pick B was 403-refused returns undefined instead of falling back to Pick A. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const stop = observeQueryCacheRefusals(client);
  try {
    const keyA = analyzeReportKey("alice", "run-1", "ws", { picked: "pick-a", trialIds: "t1", freshAfter: 0, comparisonScope: "s" });
    const keyB = analyzeReportKey("alice", "run-1", "ws", { picked: "pick-b", trialIds: "t1", freshAfter: 0, comparisonScope: "s" });
    await client.fetchQuery({ queryKey: keyA, queryFn: /** Load pick A report. */ async () => ({ ready: { analysisId: "a1" } }) });
    await client.fetchQuery({ queryKey: keyB, queryFn: /** Load pick B report. */ async () => ({ ready: { analysisId: "b1" } }) });
    // Refuse Pick B with 403, then overwrite with 503.
    const queryB = client.getQueryCache().find({ queryKey: keyB, exact: true })!;
    queryB.setState({ status: "error", error: new CustomBenchmarkRequestError("Forbidden", 403) });
    queryB.setState({ status: "error", error: new CustomBenchmarkRequestError("Unavailable", 503) });

    const prefix = analyzeReportKey("alice", "run-1", "ws", { trialIds: "t1", freshAfter: 0, comparisonScope: "s" });
    expect(isQueryScopeAccessRefused(client, { queryKey: prefix })).toBe(true);
    const entries = client.getQueryCache().findAll({ queryKey: prefix });
    expect(entries).toHaveLength(2);
    expect(entries.some(/** Detect refusal across any pick entry. */ (entry) => isQueryAccessRefused(entry))).toBe(true);

    // Even after another pick succeeds via an authorized fetch (clearing scope refusal), Pick B's own refused entry stays excluded.
    const keyC = analyzeReportKey("alice", "run-1", "ws", { picked: "pick-c", trialIds: "t1", freshAfter: 0, comparisonScope: "s" });
    await client.fetchQuery({ queryKey: keyC, queryFn: /** Load authorized pick C report. */ async () => ({ ready: { analysisId: "c1" } }) });
    expect(isQueryScopeAccessRefused(client, { queryKey: prefix })).toBe(false);
    expect(isQueryAccessRefused(queryB)).toBe(true);
    const nonRefused = client
      .getQueryCache()
      .findAll({ queryKey: prefix })
      .filter(/** Exclude individually refused report entries. */ (entry) => entry.state.data !== undefined && !isQueryAccessRefused(entry));
    expect(nonRefused.map(/** Extract analysis ids from eligible entries. */ (e) => (e.state.data as { ready: { analysisId: string } }).ready.analysisId)).toEqual(["a1", "c1"]);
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

it("suppresses Page A placeholder when uncached Page B is 403-refused before moving to Page C, then recovers after Page C succeeds", /** Scope refusal check stops Page A from leaking through Page B (403) onto Page C and restores placeholder behavior after a newer 200. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const rowA = { id: "t-a", org: "acme", name: "own-a", title: "Own A", domain: null, category: null, difficulty: null, state: "accepted" as const, version: 1, digest: "da", tags: [], appSlugs: [], createdAt: "2026-12-01T00:00:00Z", provenance: "contributed" as const, visibility: "private" as const, isFork: false, sourceBenchmark: null, forkOrigin: null };
  const rowC = { ...rowA, id: "t-c", name: "own-c", title: "Own C" };
  type OwnTaskPage = Awaited<ReturnType<typeof datasetApi.fetchOwnTaskPage>>;
  let resolvePageC!: (page: OwnTaskPage) => void;
  const ownSpy = vi
    .spyOn(datasetApi, "fetchOwnTaskPage")
    .mockResolvedValueOnce({ items: [rowA], total: 4, limit: 1, offset: 0 })
    .mockRejectedValueOnce(new datasetApi.DatasetRequestError("Forbidden", 403))
    .mockImplementationOnce(/** Hold Page C open so we can verify Page A is NOT shown as placeholder, then resolve 200. */ () =>
      new Promise<OwnTaskPage>((resolve) => {
        resolvePageC = resolve;
      }),
    )
    .mockImplementationOnce(/** Hold Page D open so we can verify Page C IS kept as placeholder after recovery. */ () => new Promise(() => {}));

  /** Render own-task rows for a given page offset. */
  function Probe({ offset }: { readonly offset: number }) {
    const own = useOwnTaskRows("alice", offset, 1, { provenance: "contributed" });
    return <span data-testid="page">{`placeholder:${own.isPlaceholderData}|first:${own.data?.items[0]?.id ?? "none"}`}</span>;
  }

  const { rerender } = render(
    <QueryClientProvider client={client}>
      <Probe offset={0} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm Page A loaded. */ () =>
    expect(screen.getByTestId("page")).toHaveTextContent("placeholder:false|first:t-a"),
  );

  // Page B has never been cached and fails with 403.
  rerender(
    <QueryClientProvider client={client}>
      <Probe offset={1} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm Page B's 403 settled and dropped Page A placeholder. */ () => {
    expect(ownSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("page")).toHaveTextContent("placeholder:false|first:none");
  });

  // Moving to Page C must NOT fall back to Page A even though TanStack's previousQuery is Page A.
  rerender(
    <QueryClientProvider client={client}>
      <Probe offset={2} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm Page C started fetching. */ () => expect(ownSpy).toHaveBeenCalledTimes(3));
  expect(screen.getByTestId("page")).toHaveTextContent("placeholder:false|first:none");

  // Once Page C succeeds with 200, moving to Page D restores normal placeholderData from Page C.
  resolvePageC({ items: [rowC], total: 4, limit: 1, offset: 2 });
  await waitFor(/** Confirm Page C rendered authorized data. */ () =>
    expect(screen.getByTestId("page")).toHaveTextContent("placeholder:false|first:t-c"),
  );
  rerender(
    <QueryClientProvider client={client}>
      <Probe offset={3} />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm Page D started fetching and retains Page C as placeholder. */ () => {
    expect(ownSpy).toHaveBeenCalledTimes(4);
    expect(screen.getByTestId("page")).toHaveTextContent("placeholder:true|first:t-c");
  });
});

it("does not reopen a refused scope on invalidateQueries, recovers on a newer unobserved success, and masks refused same-key results", /** Invalidation never clears a scope refusal, strictly newer unobserved success does, and maskRefusedQueryResult clears refused data. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const stop = observeQueryCacheRefusals(client);
  const scopePrefix = ["scope-test", "alice"] as const;
  const keyA = [...scopePrefix, "a"] as const;
  const keyB = [...scopePrefix, "b"] as const;
  const keyC = [...scopePrefix, "c"] as const;
  client.setQueryData(keyA, { rows: ["a"] });
  const queryB = client.getQueryCache().build(client, { queryKey: keyB });
  const refusedAt = Date.now();
  queryB.setState({
    status: "error",
    error: new CustomBenchmarkRequestError("Forbidden", 403),
    errorUpdatedAt: refusedAt,
  });
  expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(true);

  // Invalidating cached success A without refetching must NOT reopen the refused scope.
  await client.invalidateQueries({ queryKey: keyA, refetchType: "none" });
  expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(true);

  // Masking a same-key refetch result clears retained data on 403 and across a later 503.
  const queryA = client.getQueryCache().find({ queryKey: keyA, exact: true })!;
  queryA.setState({ status: "error", error: new CustomBenchmarkRequestError("Forbidden", 403), errorUpdatedAt: refusedAt + 1 });
  queryA.setState({ status: "error", error: new CustomBenchmarkRequestError("Unavailable", 503), errorUpdatedAt: refusedAt + 2 });
  const masked = maskRefusedQueryResult(client, keyA, {
    data: { rows: ["a"] },
    error: new CustomBenchmarkRequestError("Unavailable", 503),
    isPlaceholderData: false,
  });
  expect(masked.data).toBeUndefined();

  // Stopping the observer and updating an already-observed query A with a strictly newer success clears scope refusal.
  stop();
  client.setQueryData(keyA, { rows: ["a2"] }, { updatedAt: refusedAt + 50 });
  expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(false);

  // A new query C succeeding after a fresh refusal also clears scope refusal.
  const stop2 = observeQueryCacheRefusals(client);
  queryB.setState({
    status: "error",
    error: new CustomBenchmarkRequestError("Forbidden", 403),
    errorUpdatedAt: refusedAt + 60,
  });
  expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(true);
  stop2();
  client.setQueryData(keyC, { rows: ["c"] }, { updatedAt: refusedAt + 100 });
  expect(isQueryScopeAccessRefused(client, { queryKey: scopePrefix })).toBe(false);
});

it("seeds pre-existing 403 refusals on observer attachment and re-renders when a refusing query is removed", /** Pre-attachment 403 survives 503 retry, and removing the refusing query updates useQueryScopeAccessRefused immediately. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const scopePrefix = ["seed-remove-scope", "alice"] as const;
  const keyRefused = [...scopePrefix, "p1"] as const;
  const preRefused = client.getQueryCache().build(client, { queryKey: keyRefused });
  preRefused.setState({
    status: "error",
    error: new CustomBenchmarkRequestError("Forbidden", 403),
    errorUpdatedAt: Date.now(),
  });

  /** Probe reactive scope-refusal state across pre-existing refusal, 503 retry, and cache removal. */
  function ScopeProbe() {
    const refused = useQueryScopeAccessRefused(scopePrefix);
    return <span data-testid="seed-remove">{`refused:${refused}`}</span>;
  }

  render(
    <QueryClientProvider client={client}>
      <ScopeProbe />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("seed-remove")).toHaveTextContent("refused:true");

  // Overwriting the seeded 403 with 503 must keep the refusal persisted.
  await act(/** Replace pre-existing 403 with 503 after observer attached. */ async () => {
    preRefused.setState({
      status: "error",
      error: new CustomBenchmarkRequestError("Unavailable", 503),
      errorUpdatedAt: Date.now() + 5,
    });
  });
  expect(screen.getByTestId("seed-remove")).toHaveTextContent("refused:true");

  // Removing the refusing query from the cache must immediately re-render scopeRefused to false.
  await act(/** Remove the refusing query from QueryCache. */ async () => {
    client.removeQueries({ queryKey: keyRefused, exact: true });
  });
  await waitFor(/** Confirm removal re-rendered the scope hook to false. */ () =>
    expect(screen.getByTestId("seed-remove")).toHaveTextContent("refused:false"),
  );
});

it("ignores auxiliary new-trials 403 refusals when gating AnalyzeBoard visibility", /** A 403 on the auxiliary new-trials query must not hide an otherwise authorized AnalyzeBoard. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0, staleTime: 30_000 } } });
  const source: analyzeBoardApi.BoardSource = { kind: "dataset", id: "ds-4", groupId: "g-1", partitionId: "" };
  type BoardRead = Awaited<ReturnType<typeof analyzeBoardApi.fetchAnalyzeBoard>>;
  type BoardStatus = Awaited<ReturnType<typeof analyzeBoardApi.fetchAnalyzeBoardStatus>>;
  const boardRead: BoardRead = {
    board_id: "b-4",
    judge_board_id: null,
    computed_at: "2026-12-01T00:00:00Z",
    scores_updating: false,
    scores_stale: false,
    board: storedBoard as unknown as BoardRead["board"],
    judge: null,
  };
  const statusSnapshot: BoardStatus = {
    board_id: "b-4",
    judge_board_id: null,
    computed_at: "2026-12-01T00:00:00Z",
    scores_updating: false,
    scores_stale: false,
    regrades: { regraded: 0, graded: 0 },
    replicated: false,
    building: false,
  };
  vi.spyOn(analyzeBoardApi, "fetchAnalyzeBoardStatus").mockResolvedValue(statusSnapshot);
  vi.spyOn(analyzeBoardApi, "fetchAnalyzeBoard").mockResolvedValue(boardRead);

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

  // Refuse the auxiliary new-trials query sharing the board prefix.
  const newTrialsKey = [
    ...analyzeBoardApi.analyzeBoardKey("alice", source.id),
    ...analyzeBoardApi.boardSourceKey(source),
    "new-trials",
    "2026-12-01T00:00:00Z",
  ];
  await act(/** Populate a 403 refusal on the auxiliary new-trials query. */ async () => {
    const aux = client.getQueryCache().build(client, { queryKey: newTrialsKey });
    aux.setState({
      status: "error",
      error: new datasetApi.DatasetRequestError("Forbidden", 403),
      errorUpdatedAt: Date.now() + 10,
    });
  });

  // Board must stay visible because new-trials is excluded from board status/REST refusal gating.
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
});
