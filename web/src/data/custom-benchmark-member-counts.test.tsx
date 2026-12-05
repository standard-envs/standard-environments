import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { CustomBenchmarkDetail } from "@/app/(app)/benchmarks/custom/[id]/custom-benchmark-detail";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { useCustomBenchmarkMemberCounts } from "@/data/custom-benchmark-members-hooks";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import * as personNamesApi from "@/data/person-names-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCustomMember, ZeroCustomMemberList } from "@/lib/zero-reads";

const zeroMocks = vi.hoisted(/** Create hoisted Zero read mocks for counts tests. */ () => ({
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

vi.mock("@/lib/identity", /** Mock contributor identity for counts tests. */ () => ({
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

vi.mock("@/lib/zero-reads", /** Mock Zero custom member hooks for counts tests. */ async (importOriginal) => {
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

beforeEach(/** Reset mocks before each counts cache test. */ () => {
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

it("applies off-page unrunnableTaskIds so Select every task excludes blocked members beyond page 1", /** Off-page blocked ids from counts exclude those tasks from select-all. */ async () => {
  const members = Array.from({ length: 105 }, /** Build 105 custom members. */ (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const offPageBlockedId = members[102].taskId;
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(105));
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map(
      members.slice(0, 100).map(/** Map page-1 member to runnable fact. */ (m) => [
        m.taskId,
        { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
      ]),
    ),
    unrunnableTaskIds: [offPageBlockedId],
  });
  zeroMocks.memberList.mockReturnValue({ items: members, total: 105 });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for page-1 counts request. */ () => expect(countsSpy).toHaveBeenCalledTimes(1));
  expect(countsSpy.mock.calls[0][1]).toHaveLength(100);
  expect(zeroMocks.memberDocuments).toHaveBeenCalledWith(BENCH_ID, members.slice(0, 100).map(/** Select id. */ (m) => m.taskId), true);
  await waitFor(/** Wait for select-all checkbox to enable. */ () => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { selection: { mode: string; taskIds?: string[] }; count: string };
  expect(launch.count).toBe("104/105");
  expect(launch.selection.mode).toBe("subset");
  expect(launch.selection.taskIds).toHaveLength(104);
  expect(launch.selection.taskIds).not.toContain(offPageBlockedId);
});

it("disables individual row and bulk selection while initial Zero counts are pending", /** Selection stays locked until initial page readiness settles. */ async () => {
  let resolveCounts!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockImplementation(
    /** Defer counts response to verify pending gating. */ () => new Promise((resolve) => { resolveCounts = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for Zero rows to render. */ () => expect(screen.getByText("Alpha Task")).toBeTruthy());
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();

  resolveCounts({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [TASK_B],
  });

  await waitFor(/** Wait for runnable row checkbox to enable. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled();
});

it("refreshes counts when an off-page member is appended and keeps uncounted blocked members out of select-all", /** Appending an off-page member changes membershipKey and gates select-all while refetching. */ async () => {
  const pageOneMembers = Array.from({ length: 100 }, /** Build 100 page-1 members. */ (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const appendedBlocked = zeroMember(100, "00000000-0000-4000-8000-000000000999", "task-blocked", "Blocked Offpage");
  const pageItems = new Map(
    pageOneMembers.map(/** Map each page-1 member to runnable fact. */ (m) => [
      m.taskId,
      { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
    ]),
  );
  let resolveSecond!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({ items: pageItems, unrunnableTaskIds: [] })
    .mockImplementationOnce(/** Hold second counts fetch open to assert select-all gating. */ () => new Promise((resolve) => { resolveSecond = resolve; }));
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(100));
  zeroMocks.memberList.mockReturnValue({ items: pageOneMembers, total: 100 });

  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for initial counts. */ () => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  expect(countsSpy).toHaveBeenCalledTimes(1);

  zeroMocks.memberList.mockReturnValue({ items: [...pageOneMembers, appendedBlocked], total: 101 });
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );

  await waitFor(/** Wait for refreshed counts call. */ () => expect(countsSpy).toHaveBeenCalledTimes(2));
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();

  resolveSecond({ items: pageItems, unrunnableTaskIds: [appendedBlocked.taskId] });
  await waitFor(/** Wait for select-all to re-enable. */ () => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { selection: { mode: string; taskIds?: string[] }; count: string };
  expect(launch.count).toBe("100/101");
  expect(launch.selection.mode).toBe("subset");
  expect(launch.selection.taskIds).not.toContain(appendedBlocked.taskId);
});

it("sends include_unrunnable=false on page flips and keeps cached benchmark-wide unrunnable ids", /** Page 2 skips the benchmark-wide scan while preserving cached unrunnable ids. */ async () => {
  const members = Array.from({ length: 105 }, /** Build 105 members. */ (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const offPageBlockedId = members[102].taskId;
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(105));
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(0, 100).map(/** Map page-1 rows. */ (m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: [offPageBlockedId],
    })
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(100).map(/** Map page-2 rows with one blocked task. */ (m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: m.taskId !== offPageBlockedId, admission: m.taskId !== offPageBlockedId ? "accepted" : "no_bundle", reason: m.taskId !== offPageBlockedId ? null : "no bundle" }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: null,
    });
  zeroMocks.memberList.mockReturnValue({ items: members, total: 105 });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for page-1 counts. */ () => expect(countsSpy).toHaveBeenCalledTimes(1));
  expect(countsSpy.mock.calls[0][3]).toBe(true);

  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(/** Wait for page-2 counts. */ () => expect(countsSpy).toHaveBeenCalledTimes(2));
  expect(countsSpy.mock.calls[1][3]).toBe(false);
  expect(countsSpy.mock.calls[1][1]).toHaveLength(5);
  await waitFor(/** Wait for select-all to enable. */ () => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { count: string };
  expect(launch.count).toBe("104/105");
});

it("refreshes benchmark-wide unrunnableTaskIds and gates selection while memberCounts refetch is in flight", /** Prefix invalidation forces include_unrunnable=true and locks selection while refetching. */ async () => {
  let resolveRefetch!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map([
        [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
        [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" }, sourceBenchmark: null, forkOrigin: null }],
      ]),
      unrunnableTaskIds: [TASK_B],
    })
    .mockImplementationOnce(/** Hold invalidation refetch open to assert selection gating. */ () => new Promise((resolve) => { resolveRefetch = resolve; }));
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  const { client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for initial counts. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();

  void client.invalidateQueries({ queryKey: customBenchmarkKeys.memberCounts("alice", BENCH_ID) });
  await waitFor(/** Wait for refetch request. */ () => expect(countsSpy).toHaveBeenCalledTimes(2));
  expect(countsSpy.mock.calls[1][3]).toBe(true);
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();

  resolveRefetch({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  await waitFor(/** Wait for Beta checkbox to unlock. */ () => expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled();
});

it("omits stale visible Zero rows absent from a partial 200 counts response and excludes them from selection", /** Stale Zero rows omitted from a settled 200 counts response are hidden and excluded. */ async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 1, gradedTrialCount: 2, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for Alpha checkbox to enable. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.queryByText("Beta Task")).toBeNull();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    selection: { mode: "subset", taskIds: [TASK_A] },
    count: "1/2",
  });
});

it("keeps newer unrunnableTaskIds when overlapping counts responses finish out of order", /** Out-of-order older counts response must not overwrite newer shared unrunnable cache. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  let resolveOlder!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  let resolveNewer!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockImplementationOnce(/** Hold older request open. */ () => new Promise((resolve) => { resolveOlder = resolve; }))
    .mockImplementationOnce(/** Hold newer request open. */ () => new Promise((resolve) => { resolveNewer = resolve; }));

  /** Render one counts consumer so we can overlap two page fetches on the same benchmark. */
  function Probe({ id, taskIds }: { id: string; taskIds: readonly string[] }) {
    const query = useCustomBenchmarkMemberCounts("alice", BENCH_ID, taskIds, true, "m1");
    return <span data-testid={id}>{JSON.stringify(query.data?.unrunnableTaskIds ?? null)}</span>;
  }

  const { rerender } = renderWithQuery(<Probe id="older" taskIds={[TASK_A]} />, client);
  await waitFor(/** Wait for first request. */ () => expect(countsSpy).toHaveBeenCalledTimes(1));

  rerender(
    <QueryClientProvider client={client}>
      <Probe id="older" taskIds={[TASK_A]} />
      <Probe id="newer" taskIds={[TASK_B]} />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for second overlapping request. */ () => expect(countsSpy).toHaveBeenCalledTimes(2));

  resolveNewer({
    items: new Map([
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [TASK_C],
  });
  await waitFor(/** Wait for newer unrunnable cache update. */ () => expect(screen.getByTestId("newer")).toHaveTextContent(JSON.stringify([TASK_C])));

  resolveOlder({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [TASK_A, TASK_B],
  });
  await waitFor(/** Wait for older page query to settle. */ () =>
    expect(
      client.getQueryData(customBenchmarkKeys.memberCountsForPage("alice", BENCH_ID, [TASK_A], "m1")),
    ).toBeDefined(),
  );
  expect(client.getQueryData(customBenchmarkKeys.memberUnrunnable("alice", BENCH_ID, "m1"))).toEqual([TASK_C]);
  expect(screen.getByTestId("older")).toHaveTextContent(JSON.stringify([TASK_C]));
  expect(screen.getByTestId("newer")).toHaveTextContent(JSON.stringify([TASK_C]));
});

it("reflects updated shared unrunnableTaskIds when returning to a cached page within staleTime", /** Cached page 1 overlays live shared unrunnable updates reconciled on page 2. */ async () => {
  const members = Array.from({ length: 105 }, /** Build 105 members. */ (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const offPageTaskId = members[102].taskId;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(105));
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(0, 100).map(/** Map page-1 members. */ (m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: [offPageTaskId],
    })
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(100).map(/** Map page-2 members with task 102 now runnable. */ (m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: null,
    });
  zeroMocks.memberList.mockReturnValue({ items: members, total: 105 });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await waitFor(/** Wait for page-1 counts. */ () => expect(countsSpy).toHaveBeenCalledTimes(1));

  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(/** Wait for page-2 counts. */ () => expect(countsSpy).toHaveBeenCalledTimes(2));

  fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
  await waitFor(/** Wait for cached page 1 to enable select-all. */ () => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  expect(countsSpy).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { selection: { mode: string }; count: string };
  expect(launch.count).toBe("105/105");
  expect(launch.selection.mode).toBe("all");
});

it("retains omitted stale Zero member exclusions in shared cache across page flips", /** Omitted page-1 ids stay in the shared unrunnable cache after navigating to page 2. */ async () => {
  const members = Array.from({ length: 105 }, /** Build 105 members. */ (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const missingOnPageOne = members[0].taskId;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(105));
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(1, 100).map(/** Omit member 0 from page-1 response. */ (m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: [],
    })
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(100).map(/** Return runnable page-2 facts. */ (m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: null,
    });
  zeroMocks.memberList.mockReturnValue({ items: members, total: 105 });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await waitFor(/** Wait for page-1 counts. */ () => expect(countsSpy).toHaveBeenCalledTimes(1));

  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(/** Wait for page-2 counts. */ () => expect(countsSpy).toHaveBeenCalledTimes(2));
  await waitFor(/** Wait for select-all to enable. */ () => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as {
    selection: { mode: string; taskIds?: string[] };
    count: string;
  };
  expect(launch.count).toBe("104/105");
  expect(launch.selection.mode).toBe("subset");
  expect(launch.selection.taskIds).not.toContain(missingOnPageOne);
});

it("refreshes counts when a member review state changes in place in Zero", /** In-place task.state updates change membershipKey and refetch readiness. */ async () => {
  const pendingRow = { ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), state: "pending_review" };
  const acceptedRow = { ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), state: "accepted" };
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map([
        [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: false, admission: "unapproved", reason: "awaiting review" }, sourceBenchmark: null, forkOrigin: null }],
      ]),
      unrunnableTaskIds: [TASK_A],
    })
    .mockResolvedValueOnce({
      items: new Map([
        [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      ]),
      unrunnableTaskIds: [],
    });
  zeroMocks.memberList.mockReturnValue({ items: [pendingRow], total: 1 });

  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for initial unapproved counts. */ () => expect(countsSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();

  zeroMocks.memberList.mockReturnValue({ items: [acceptedRow], total: 1 });
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for refreshed counts after state change. */ () => expect(countsSpy).toHaveBeenCalledTimes(2));
  await waitFor(/** Confirm accepted task checkbox unlocks. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
});
