import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { CustomBenchmarkDetail } from "@/app/(app)/benchmarks/custom/[id]/custom-benchmark-detail";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys, useMembersRefreshOnSettle } from "@/data/custom-benchmarks-hooks";
import * as personNamesApi from "@/data/person-names-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { useRunGroups } from "@/data/run-groups-hooks";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCustomMember, ZeroCustomMemberList } from "@/lib/zero-reads";

const zeroMocks = vi.hoisted(/** Create hoisted Zero read mocks for member fallback tests. */ () => ({
  memberList: vi.fn<
    (benchmarkId?: string, enabled?: boolean) => ZeroCustomMemberList | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined
  >(),
  memberDocuments: vi.fn(),
  benchmark: vi.fn(),
  community: vi.fn(),
  personNames: vi.fn(),
}));

vi.mock("next/navigation", /** Mock Next.js router hooks for Tasks detail rendering. */ () => ({
  useRouter: /** Return stubbed router methods. */ () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  usePathname: /** Return the custom benchmark detail path. */ () => "/benchmarks/custom/11111111-1111-4111-8111-111111111111",
  useSearchParams: /** Default to the Tasks tab. */ () => new URLSearchParams("view=tasks"),
}));

vi.mock("@/lib/identity", /** Mock contributor identity for member tests. */ () => ({
  useIdentity: /** Return contributor identity. */ () => ({
    identity: { userId: "alice", email: "alice@example.test", displayName: "Alice", role: "contributor" as const },
    capabilities: { canWrite: true, canManage: false },
  }),
}));

vi.mock("@/lib/live-events", /** Stub live-event subscriptions for unit tests. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/live-events")>();
  return {
    ...actual,
    useLiveSubjects: /** No-op live subject subscription. */ () => {},
    useLiveEventVersion: /** Static live event version. */ () => 0,
  };
});

vi.mock("@/app/(app)/runs/benchmark-run-launcher", /** Render launch selection summary JSON for assertions. */ () => ({
  MAX_SUBSET_TASKS: 500,
  BenchmarkRunLauncher: /** Echo selection payload for test assertions. */ ({
    taskSelection,
    selectedTaskCount,
    totalTaskCount,
  }: {
    taskSelection: unknown;
    selectedTaskCount: number;
    totalTaskCount: number;
  }) => (
    <div data-testid="launch">{JSON.stringify({ selection: taskSelection, count: `${selectedTaskCount}/${totalTaskCount}` })}</div>
  ),
}));

vi.mock("@/lib/zero-reads", /** Mock Zero custom member hooks for fallback tests. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...actual,
    useZeroCustomBenchmark: /** Return mocked benchmark row. */ () => zeroMocks.benchmark(),
    useZeroCommunityBenchmarks: /** Return mocked community list. */ () => zeroMocks.community(),
    useZeroCustomMemberList: /** Forward member list calls to mock. */ (...args: unknown[]) => zeroMocks.memberList(...(args as [])),
    useZeroCustomMemberDocuments: /** Forward member documents calls to mock. */ (...args: unknown[]) => zeroMocks.memberDocuments(...args),
    useZeroPersonNames: /** Return mocked person names. */ () => zeroMocks.personNames(),
  };
});

const BENCH_ID = "11111111-1111-4111-8111-111111111111";
const TASK_A = "22222222-2222-4222-8222-222222222221";
const TASK_B = "22222222-2222-4222-8222-222222222222";
const TASK_C = "22222222-2222-4222-8222-222222222223";

/** Build one replicated custom benchmark member row. */
function zeroMember(ordinal: number, taskId: string, name: string, title: string): ZeroCustomMember {
  return {
    benchmarkId: BENCH_ID,
    ordinal,
    taskId,
    taskDigest: `sha256:${name}`,
    contributorId: "alice",
    org: "acme",
    name,
    title,
    domain: "Software Engineering",
    category: "Debugging",
    difficulty: "medium",
    tags: ["python"],
    appSlugs: [],
    primaryDomainKey: "software_engineering",
    primaryCapabilityKey: "debugging",
    visibility: "private",
    provenance: "human",
    state: "accepted",
    version: 1,
    digest: `sha256:${name}`,
    forkedFromDigest: null,
    createdAt: Date.parse("2026-12-01T00:00:00Z"),
  };
}

/** Build one REST custom member fixture for fallback and revocation tests. */
function restMember(
  ordinal: number,
  taskId: string,
  name: string,
  title: string,
  runnable = true,
): customBenchmarksApi.CustomBenchmarkMember {
  return {
    ordinal,
    runCount: 1,
    gradedTrialCount: 2,
    canRun: true,
    task: {
      id: taskId,
      org: "acme",
      name,
      title,
      domain: null,
      category: null,
      difficulty: null,
      state: "accepted",
      version: 1,
      digest: `sha256:${name}`,
      tags: [],
      appSlugs: [],
      createdAt: "2026-12-01T00:00:00Z",
      provenance: "contributed",
      visibility: "private",
      contributorId: "alice",
      isFork: false,
      sourceBenchmark: null,
      forkOrigin: null,
      runReadiness: runnable
        ? { runnable: true, admission: "accepted", reason: null }
        : { runnable: false, admission: "no_bundle", reason: "no bundle" },
    },
  };
}

/** Build one custom benchmark header row for detail rendering. */
function benchmarkHeader(taskCount: number): customBenchmarksApi.CustomBenchmark {
  return {
    benchmarkId: BENCH_ID,
    ownerId: "alice",
    canEdit: true,
    canShare: true,
    canLaunch: true,
    canPublish: false,
    locked: false,
    hasPrompts: false,
    name: "My Custom Bench",
    description: "Bench description",
    visibility: "private",
    domainKeys: [],
    capabilityKeys: [],
    environmentKeys: [],
    taxonomyVersion: "v1",
    tags: [],
    taskCount,
    archivedAt: null,
    createdAt: "2026-12-01T00:00:00Z",
    updatedAt: "2026-12-01T00:00:00Z",
  };
}

/** Wrap a test tree in a fresh no-retry QueryClientProvider. */
function renderWithQuery(
  ui: React.ReactElement,
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  return {
    client,
    ...render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>),
  };
}

beforeEach(/** Reset mocks before each custom member fallback test. */ () => {
  vi.restoreAllMocks();
  zeroMocks.memberList.mockReset();
  zeroMocks.memberDocuments.mockReset();
  zeroMocks.benchmark.mockReturnValue(undefined);
  zeroMocks.community.mockReturnValue(undefined);
  zeroMocks.personNames.mockReturnValue({ rows: [{ userId: "acme", displayName: "Acme Corp", role: "contributor" }], held: false });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(3));
  vi.spyOn(customBenchmarksApi, "fetchBehindForksSummary").mockResolvedValue(false);
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
});

afterEach(/** Unmount rendered trees after each test. */ () => {
  cleanup();
});

it("reads custom benchmark members and visible documents from Zero without REST member walks or identity/names calls", /** Zero renders Tasks rows, warms visible documents, applies counts, and saves reorders with zero REST walks. */ async () => {
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  const orderSpy = vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockResolvedValue(undefined);
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 2, gradedTrialCount: 5, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: false, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: "Terminal-Bench", forkOrigin: null }],
      [TASK_C, { taskId: TASK_C, runCount: 1, gradedTrialCount: 1, canRun: true, runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [TASK_C],
  });
  zeroMocks.memberList.mockReturnValue({
    items: [
      zeroMember(0, TASK_A, "alpha", "Alpha Task"),
      zeroMember(1, TASK_B, "beta", "Beta Task"),
      zeroMember(2, TASK_C, "gamma", "Gamma Task"),
    ],
    total: 3,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for Zero member rows to render. */ () => expect(screen.getByText("Alpha Task")).toBeTruthy());
  expect(screen.getByText("Beta Task")).toBeTruthy();
  expect(screen.getByText("Gamma Task")).toBeTruthy();
  expect(membersSpy).not.toHaveBeenCalled();
  expect(personNamesApi.fetchPersonNames).not.toHaveBeenCalled();
  expect(countsSpy).toHaveBeenCalledWith(BENCH_ID, [TASK_A, TASK_B, TASK_C], expect.any(AbortSignal), true);
  expect(zeroMocks.memberDocuments).toHaveBeenCalledWith(BENCH_ID, [TASK_A, TASK_B, TASK_C], true);

  await waitFor(/** Wait for batched graded trial count. */ () => expect(screen.getByText("5")).toBeTruthy());
  expect(screen.getByRole("button", { name: "Fork acme/alpha" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Fork acme/beta" })).toBeNull();

  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    selection: { mode: "subset", taskIds: [TASK_A, TASK_B] },
    count: "2/3",
  });

  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  fireEvent.click(screen.getByRole("button", { name: "Save order" }));
  await waitFor(/** Confirm reordered list posts to API. */ () => expect(orderSpy).toHaveBeenCalledWith(BENCH_ID, [TASK_B, TASK_A, TASK_C], [TASK_A, TASK_B, TASK_C]));
});

it("fails closed on Zero revocation and falls back to REST without retaining stale Zero members", /** Revocation skips counts and displays fresh REST rows when authorized. */ async () => {
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restMember(0, TASK_A, "alpha", "Rest Alpha")],
    total: 1, limit: 500, offset: 0,
  });
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts");
  zeroMocks.memberList.mockReturnValue({ zeroReadRevokedAt: Date.now() });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for REST fallback row. */ () => expect(screen.getByText("Rest Alpha")).toBeTruthy());
  expect(membersSpy).toHaveBeenCalledTimes(1);
  expect(countsSpy).not.toHaveBeenCalled();
});

it("masks cached REST member rows on Zero revocation until a fresh REST read confirms access", /** Cached REST rows stay hidden while post-revocation REST is pending or refuses with 403, then appear on 200. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const stale = restMember(0, TASK_A, "alpha", "Stale Cached Alpha");
  client.setQueryData(customBenchmarkKeys.members("alice", BENCH_ID), [stale]);
  let rejectRest!: (error: Error) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementationOnce(
    /** Hold post-revocation REST check open so cached rows stay hidden. */ () => new Promise((_, reject) => { rejectRest = reject; }),
  );
  zeroMocks.memberList.mockReturnValue({ zeroReadRevokedAt: Date.now() });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);

  await waitFor(/** Confirm fresh REST fetch started despite fresh cache. */ () => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.queryByText("Stale Cached Alpha")).toBeNull();
  expect(screen.queryByRole("checkbox", { name: "Select Stale Cached Alpha" })).toBeNull();

  rejectRest(new customBenchmarksApi.CustomBenchmarkRequestError("Forbidden", 403));
  await waitFor(/** Confirm 403 error renders with stale cached rows still hidden. */ () => expect(screen.getByText(/Forbidden/i)).toBeTruthy());
  expect(screen.queryByText("Stale Cached Alpha")).toBeNull();

  // Retry succeeds with 200: fresh authorized rows now render.
  membersSpy.mockResolvedValueOnce({
    items: [restMember(0, TASK_A, "alpha", "Fresh Authorized Alpha")],
    total: 1, limit: 500, offset: 0,
  });
  const forbiddenAlert = screen.getByText(/Forbidden/i).closest<HTMLElement>("[role='alert']");
  expect(forbiddenAlert).not.toBeNull();
  fireEvent.click(within(forbiddenAlert!).getByRole("button", { name: "Retry" }));
  await waitFor(/** Confirm fresh 200 rows appear after Retry. */ () => expect(screen.getByText("Fresh Authorized Alpha")).toBeTruthy());
});

it("fails closed on 404 from batched counts without leaving stale Zero members visible", /** Counts 404 unmounts Zero rows and shows the access error without falling back to REST. */ async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError("Custom benchmark not found", 404),
  );
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Stale Zero Alpha")],
    total: 1,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for 404 banner. */ () => expect(screen.getByText(/Custom benchmark not found/i)).toBeTruthy());
  expect(screen.queryByText("Stale Zero Alpha")).toBeNull();
  expect(membersSpy).not.toHaveBeenCalled();
});

it("falls back to REST members when batched counts hits a non-access error", /** A 503 counts error triggers REST member fallback. */ async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503),
  );
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restMember(0, TASK_A, "alpha", "Fallback Alpha")],
    total: 1, limit: 500, offset: 0,
  });
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")],
    total: 1,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for REST fallback row. */ () => expect(screen.getByText("Fallback Alpha")).toBeTruthy());
  expect(membersSpy).toHaveBeenCalledTimes(1);
});

it("invalidates visible memberCounts on run settle without walking REST members", /** Settling a run group invalidates memberCounts while making zero REST member walks. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  const baseGroup = {
    groupId: "grp-1",
    benchmarkId: BENCH_ID,
    progress: { queuedCount: 0, runningCount: 1, succeededCount: 0, failedCount: 0, cancelledCount: 0, totalCount: 1 },
  } as unknown as runGroupsApi.RunGroup;
  const settledGroup = {
    ...baseGroup,
    progress: { queuedCount: 0, runningCount: 0, succeededCount: 1, failedCount: 0, cancelledCount: 0 },
  } as unknown as runGroupsApi.RunGroup;
  const groupsSpy = vi.spyOn(runGroupsApi, "fetchRunGroups")
    .mockResolvedValueOnce({ items: [baseGroup], total: 1, limit: 50, offset: 0 })
    .mockResolvedValueOnce({ items: [settledGroup], total: 1, limit: 50, offset: 0 });
  /** Mount the settle watcher and expose the current active-run state so the test waits for commit. */
  function Probe() {
    const source = runGroupsApi.customBenchmarkSource(BENCH_ID);
    useMembersRefreshOnSettle("alice", source, BENCH_ID);
    const groups = useRunGroups("alice", source, { limit: 50, offset: 0 });
    const running = groups.data?.items[0]?.progress.runningCount;
    let statusLabel = "settled";
    if (running == null) statusLabel = "loading";
    else if (running > 0) statusLabel = "running";
    return <span data-testid="status">{statusLabel}</span>;
  }
  renderWithQuery(<Probe />, client);
  await waitFor(/** Wait for running group snapshot. */ () => expect(screen.getByTestId("status")).toHaveTextContent("running"));
  await client.refetchQueries({ queryKey: ["run-groups"] });
  await waitFor(/** Wait for settled group fetch. */ () => expect(groupsSpy).toHaveBeenCalledTimes(2));
  await waitFor(/** Confirm memberCounts prefix was invalidated. */ () =>
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: customBenchmarkKeys.memberCounts("alice", BENCH_ID) }),
  );
  expect(membersSpy).not.toHaveBeenCalled();
});

it("retains Zero-backed MemberTable and unsaved order when switching from Tasks to Runs and back", /** Hiding Tasks preserves unsaved drag/reorder drafts without unmounting MemberTable. */ async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  zeroMocks.memberList.mockImplementation(/** Yield undefined when disabled and rows when enabled. */ (_id?: string, enabled?: boolean) =>
    enabled === false
      ? undefined
      : { items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")], total: 2 },
  );

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for Zero rows. */ () => expect(screen.getByText("Alpha Task")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  fireEvent.click(screen.getByRole("tab", { name: /^Runs/i }));
  fireEvent.click(screen.getByRole("tab", { name: /^Tasks/i }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
});

it("keeps MemberTable mounted with unsaved order during non-access counts fallback until REST settles", /** Counts 503 keeps unsaved drafts mounted while gating selection until REST arrives. */ async () => {
  let rejectSecond!: (error: Error) => void;
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map([
        [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
        [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      ]),
      unrunnableTaskIds: [],
    })
    .mockImplementationOnce(/** Defer second counts call to inject 503. */ () => new Promise((_, reject) => { rejectSecond = reject; }));
  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold REST fallback open to verify gating. */ () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for initial counts. */ () => expect(countsSpy).toHaveBeenCalledTimes(1));
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  await waitFor(/** Wait for reordered counts call. */ () => expect(countsSpy).toHaveBeenCalledTimes(2));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  rejectSecond(new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503));
  await waitFor(/** Wait for REST fallback to start. */ () => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();

  resolveRest({
    items: [restMember(0, TASK_A, "alpha", "Alpha Task", true), restMember(1, TASK_B, "beta", "Beta Task", false)],
    total: 2, limit: 500, offset: 0,
  });
  await waitFor(/** Wait for REST readiness to unlock runnable row. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
});

it("preserves unsaved order and gates selection during a Zero disconnect fallback until REST settles", /** Disconnect keeps Zero rows mounted with selection gated until REST answers. */ async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold REST fallback open to verify gating. */ () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for initial counts. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  zeroMocks.memberList.mockReturnValue(undefined);
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for REST fallback fetch. */ () => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();

  resolveRest({
    items: [restMember(0, TASK_A, "alpha", "Alpha Task", true), restMember(1, TASK_B, "beta", "Beta Task", true)],
    total: 2, limit: 500, offset: 0,
  });
  await waitFor(/** Confirm selection unlocks after REST settles. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
});

it("refetches REST and gates selection during disconnect fallback even with fresh cached REST rows", /** Fresh pre-Zero REST cache must not bypass restFallbackPending or skip refetch. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const staleRestMember = restMember(0, TASK_A, "alpha", "Stale Cached Alpha", true);
  client.setQueryData(customBenchmarkKeys.members("alice", BENCH_ID), [staleRestMember]);

  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  let resolveFreshRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold fresh REST fallback open to verify gating. */ () => new Promise((resolve) => { resolveFreshRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")],
    total: 1,
  });

  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await waitFor(/** Wait for Zero counts. */ () => expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).not.toBeDisabled());
  expect(membersSpy).not.toHaveBeenCalled();

  zeroMocks.memberList.mockReturnValue(undefined);
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm fresh REST refetch starts. */ () => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByText("Zero Alpha")).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).toBeDisabled();

  resolveFreshRest({
    items: [restMember(0, TASK_A, "alpha", "Fresh Rest Alpha", false)],
    total: 1, limit: 500, offset: 0,
  });
  await waitFor(/** Confirm fresh REST rows replace Zero snapshot. */ () => expect(screen.getByText("Fresh Rest Alpha")).toBeTruthy());
  expect(screen.getByRole("checkbox", { name: "Select Fresh Rest Alpha" })).toBeDisabled();
});

it("keeps Zero rows and readiness gating on a failed fallback fetch even when stale REST rows are cached", /** Failed non-access fallback keeps Zero rows gated instead of exposing stale REST rows. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData(customBenchmarkKeys.members("alice", BENCH_ID), [restMember(0, TASK_A, "alpha", "Stale Cached Alpha", true)]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")],
    total: 1,
  });

  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await waitFor(/** Wait for Zero counts. */ () => expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).not.toBeDisabled());

  zeroMocks.memberList.mockReturnValue(undefined);
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );
  await waitFor(/** Confirm 503 error surfaces while Zero row stays mounted and gated. */ () => expect(screen.getByText(/temporarily unavailable/i)).toBeTruthy());
  expect(screen.getByText("Zero Alpha")).toBeTruthy();
  expect(screen.queryByText("Stale Cached Alpha")).toBeNull();
  expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
});
