import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { CustomBenchmarkDetail } from "@/app/(app)/benchmarks/custom/[id]/custom-benchmark-detail";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { useMemberTableCounts } from "@/data/custom-benchmark-member-counts";
import * as personNamesApi from "@/data/person-names-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCustomMember, ZeroCustomMemberList } from "@/lib/zero-reads";

const zeroMocks = vi.hoisted(/** Create hoisted Zero read mocks for counts tests. */ () => ({
  memberList: vi.fn<
    (benchmarkId?: string, enabled?: boolean) => ZeroCustomMemberList | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined
  >(),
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
    useZeroPersonNames: /** Return mocked person names. */ () => zeroMocks.personNames(),
  };
});

// The test about later pages lowers the page size, so only the rows it asks about render.
const paging = vi.hoisted(/** Hold the lowered page size. */ () => ({ size: undefined as number | undefined }));
vi.mock("@/lib/zero-custom-members", /** Let a test lower the default page size. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-custom-members")>();
  return {
    ...actual,
    /** The real default page size, unless the running test lowered it. */
    get DEFAULT_MEMBER_PAGE_SIZE() { return paging.size ?? actual.DEFAULT_MEMBER_PAGE_SIZE; },
  };
});

const BENCH_ID = "11111111-1111-4111-8111-111111111111";
const TASK_A = "22222222-2222-4222-8222-222222222221";
const TASK_B = "22222222-2222-4222-8222-222222222222";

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
    signedInRunCount: 0,
    signedInGradedTrialCount: 0,
    runReadiness: { runnable: true, admission: "accepted", reason: null },
    runKeys: [{ key: "user:alice" }],
    viewerCounts: [],
    forkFacts: null,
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
  paging.size = undefined;
  zeroMocks.memberList.mockReset();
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

it("does not treat a missing replica member as launchable", /** A stale order entry must not enter a launch. */ () => {
  const { result } = renderHook(/** Read selection for an absent member. */ () => useMemberTableCounts({ fromZero: true, readinessPending: false, visibleTaskIds: [], pageStart: 0, byId: new Map() }));
  expect(result.current.isMemberReadinessKnown(TASK_A)).toBe(false);
});

it("uses complete Zero facts without requesting counts", /** Complete facts need no extra reads. */ async () => {
  const row = {
    ...zeroMember(0, TASK_A, "alpha", "Alpha Task"),
    signedInRunCount: 3,
    signedInGradedTrialCount: 2,
    runReadiness: { runnable: true, admission: "accepted", reason: null },
    runKeys: [{ key: "user:alice" }],
    viewerCounts: [{ key: "user:alice", runCount: 7, gradedTrialCount: 5 }],
    forkFacts: null,
  };
  const counts = vi.spyOn(globalThis, "fetch");
  zeroMocks.memberList.mockReturnValue({ items: [row], partial: false });
  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for the member to render. */ () => expect(screen.getByText("Alpha Task")).toBeTruthy());
  expect(counts.mock.calls.filter(/** Count only removed endpoint calls. */ ([url]) => String(url).includes("/tasks/counts"))).toHaveLength(0);
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled();
});

it("selects only runnable stored members beyond the visible page", /** An off-page blocked member never enters select-all. */ async () => {
  paging.size = 3;
  const members = Array.from({ length: 5 }, /** Build one stored row per member. */ (_, i) => ({
    ...zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
    runReadiness: { runnable: i !== 4, admission: i === 4 ? "no_bundle" : "accepted", reason: i === 4 ? "no bundle" : null },
  }));
  const counts = vi.spyOn(globalThis, "fetch");
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(5));
  zeroMocks.memberList.mockReturnValue({ items: members, partial: false });
  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for complete member facts. */ () => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { selection: { mode: string; taskIds?: string[] }; count: string };
  expect(launch.count).toBe("4/5");
  expect(launch.selection.mode).toBe("subset");
  expect(launch.selection.taskIds).not.toContain(members[4].taskId);
  expect(counts.mock.calls.filter(/** Count only removed endpoint calls. */ ([url]) => String(url).includes("/tasks/counts"))).toHaveLength(0);
});

it("keeps selection gated when a replica member lacks stored readiness", /** Missing facts trigger a fresh authorized member read. */ async () => {
  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const rest = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold the authorized fallback open. */ () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({ items: [{ ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), runReadiness: null }], partial: false });
  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** The incomplete replica starts a member GET. */ () => expect(rest).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("checkbox", { name: "Select Alpha Task" })).toBeNull();
  resolveRest({ items: [], total: 0, limit: 500, offset: 0 });
  await waitFor(/** The authorized empty result replaces incomplete rows. */ () => expect(screen.queryByText("Alpha Task")).toBeNull());
});

it("updates selection when stored readiness changes without a membership change", /** A newly blocked replica member cannot enter the launch. */ async () => {
  const a = zeroMember(0, TASK_A, "alpha", "Alpha Task");
  const b = zeroMember(1, TASK_B, "beta", "Beta Task");
  zeroMocks.memberList.mockReturnValue({ items: [a, b], partial: false });
  const counts = vi.spyOn(globalThis, "fetch");
  const { client, rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for initial member rows. */ () => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  zeroMocks.memberList.mockReturnValue({ items: [a, { ...b, runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" } }], partial: false });
  rerender(<QueryClientProvider client={client}><CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" /></QueryClientProvider>);
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({ selection: { mode: "subset", taskIds: [TASK_A] }, count: "1/2" });
  expect(counts.mock.calls.filter(/** Count only removed endpoint calls. */ ([url]) => String(url).includes("/tasks/counts"))).toHaveLength(0);
});
