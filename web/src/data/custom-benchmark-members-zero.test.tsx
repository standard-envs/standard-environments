import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { CustomBenchmarkDetail } from "@/app/(app)/benchmarks/custom/[id]/custom-benchmark-detail";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys, useMembersRefreshOnSettle } from "@/data/custom-benchmarks-hooks";
import { useCustomBenchmarkMembers } from "@/data/custom-benchmark-members-hooks";
import * as personNamesApi from "@/data/person-names-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { useRunGroups } from "@/data/run-groups-hooks";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCustomMember, ZeroCustomMemberList } from "@/lib/zero-reads";

const zeroMocks = vi.hoisted(/** Create hoisted Zero read mocks for member fallback tests. */ () => ({
  memberList: vi.fn<
    (benchmarkId?: string, enabled?: boolean) => ZeroCustomMemberList | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined
  >(),
  benchmark: vi.fn(),
  community: vi.fn(),
  personNames: vi.fn(),
}));

const navigation = vi.hoisted(/** Hold each test's benchmark query. */ () => ({ search: "view=tasks" }));

vi.mock("next/navigation", /** Mock Next.js router hooks for benchmark detail rendering. */ () => ({
  useRouter: /** Return stubbed router methods. */ () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  usePathname: /** Return the custom benchmark detail path. */ () => "/benchmarks/custom/11111111-1111-4111-8111-111111111111",
  useSearchParams: /** Read the test's benchmark query. */ () => new URLSearchParams(navigation.search),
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
    useZeroPersonNames: /** Return mocked person names. */ () => zeroMocks.personNames(),
  };
});

const qaMocks = vi.hoisted(/** Hold an optional Task QA access answer for the catalog test. */ () => ({ access: undefined as unknown }));
vi.mock("@/data/chat-access", /** Let one test open Task QA; the rest read the real access hook. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/data/chat-access")>();
  return {
    ...actual,
    useChatAccess: /** Return the test's access when set. */ (...args: Parameters<typeof actual.useChatAccess>) => {
      const real = actual.useChatAccess(...args);
      return (qaMocks.access as typeof real | undefined) ?? real;
    },
  };
});
vi.mock("@/components/task-qa", /** Render Task QA's task catalog props for assertions. */ () => ({
  TaskQa: /** Show the catalog Task QA would start a chat from, and its error. */ ({ availableTasks, availableTasksPending, availableTasksError }: { availableTasks: { id: string }[]; availableTasksPending?: boolean; availableTasksError?: string }) => (
    <pre data-testid="qa-catalog">{`${availableTasksPending ? "pending" : "ready"}:${availableTasks.length}${availableTasksError ? `:${availableTasksError}` : ""}`}</pre>
  ),
}));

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
    signedInRunCount: 0,
    signedInGradedTrialCount: 0,
    runReadiness: { runnable: true, admission: "accepted", reason: null },
    runKeys: [{ key: "user:alice" }],
    viewerCounts: [],
    forkFacts: null,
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
  navigation.search = "view=tasks";
  vi.restoreAllMocks();
  zeroMocks.memberList.mockReset();
  zeroMocks.benchmark.mockReturnValue(undefined);
  zeroMocks.community.mockReturnValue(undefined);
  zeroMocks.personNames.mockReturnValue({ rows: [{ userId: "acme", displayName: "Acme Corp", role: "contributor" }], held: false });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(3));
  vi.spyOn(customBenchmarksApi, "fetchBehindForksSummary").mockResolvedValue(false);
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
});

afterEach(/** Unmount rendered trees and drop any Task QA access override. */ () => {
  qaMocks.access = undefined;
  cleanup();
});

it("maps viewer counts and updates them when the replica changes", /** Stored facts drive rows without a counts request. */ () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const row = {
    ...zeroMember(0, TASK_A, "alpha", "Alpha Task"),
    signedInRunCount: 3, signedInGradedTrialCount: 2,
    viewerCounts: [
      { key: "audience:evidence", runCount: 5, gradedTrialCount: 4 },
      { key: "user:alice", runCount: 7, gradedTrialCount: 6 },
    ],
  };
  zeroMocks.memberList.mockReturnValue({ items: [row], partial: false });
  const counts = vi.spyOn(globalThis, "fetch");
  const { result, rerender } = renderHook(/** Read the complete replica list. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
    wrapper: /** Supply a fresh query cache. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  expect(result.current.data?.[0]).toMatchObject({ runCount: 7, gradedTrialCount: 6, canRun: true });
  zeroMocks.memberList.mockReturnValue({ items: [{ ...row, viewerCounts: [{ key: "user:alice", runCount: 9, gradedTrialCount: 8 }] }], partial: false });
  rerender();
  expect(result.current.data?.[0]).toMatchObject({ runCount: 9, gradedTrialCount: 8 });
  expect(counts.mock.calls.filter(/** Count only removed endpoint calls. */ ([url]) => String(url).includes("/tasks/counts"))).toHaveLength(0);
});

it("falls back when a fork's viewer-specific origin is missing", /** A missing origin is not a known null. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  zeroMocks.memberList.mockReturnValue({ items: [{
    ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), forkedFromDigest: "sha256:parent",
    forkFacts: { ready: true, sourceBenchmark: "Original", viewerOrigins: [] },
  }], partial: false });
  const rest = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restMember(0, TASK_A, "alpha", "Alpha Task")], total: 1, limit: 500, offset: 0,
  });
  const { result } = renderHook(/** Read members through the fallback. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
    wrapper: /** Supply a fresh query cache. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await waitFor(/** Wait for the authorized fallback. */ () => expect(result.current.fromZero).toBe(false));
  await waitFor(/** Confirm the fresh REST member is shown. */ () => expect(result.current.data?.[0]?.runCount).toBe(1));
  expect(rest).toHaveBeenCalledTimes(1);
});

it("maps the authorized fork origin and accepts an explicit null", /** Each viewer sees only its own stored fork facts. */ () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const fork = { ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), forkedFromDigest: "sha256:parent",
    forkFacts: { ready: true, sourceBenchmark: "Original", viewerOrigins: [{ viewerId: "alice", origin: { version: 1, latest_version: 3, can_update: true } }] } };
  zeroMocks.memberList.mockReturnValue({ items: [fork], partial: false });
  const { result, rerender } = renderHook(/** Read the authorized fork fact. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
    wrapper: /** Supply a fresh query cache. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  expect(result.current.data?.[0].task).toMatchObject({ sourceBenchmark: "Original", forkOrigin: { version: 1, latestVersion: 3, canUpdate: true } });
  zeroMocks.memberList.mockReturnValue({ items: [{ ...fork, forkFacts: { ...fork.forkFacts, viewerOrigins: [{ viewerId: "alice", origin: null }] } }], partial: false });
  rerender();
  expect(result.current.data?.[0].task).toMatchObject({ sourceBenchmark: "Original", forkOrigin: null });
});

it("reads custom benchmark member facts from Zero and saves reorders without extra reads", /** Replica facts render the table without counts or document reads. */ async () => {
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  const orderSpy = vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockResolvedValue(undefined);
  const countsSpy = vi.spyOn(globalThis, "fetch");
  zeroMocks.memberList.mockReturnValue({
    items: [
      { ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), signedInRunCount: 2, signedInGradedTrialCount: 5 },
      { ...zeroMember(1, TASK_B, "beta", "Beta Task"), runKeys: [] },
      { ...zeroMember(2, TASK_C, "gamma", "Gamma Task"), runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" } },
    ],
    partial: false,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for Zero member rows to render. */ () => expect(screen.getByText("Alpha Task")).toBeTruthy());
  expect(screen.getByText("Beta Task")).toBeTruthy();
  expect(screen.getByText("Gamma Task")).toBeTruthy();
  expect(membersSpy).not.toHaveBeenCalled();
  expect(personNamesApi.fetchPersonNames).not.toHaveBeenCalled();
  expect(countsSpy.mock.calls.filter(/** Count only removed endpoint calls. */ ([url]) => String(url).includes("/tasks/counts"))).toHaveLength(0);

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
  const countsSpy = vi.spyOn(globalThis, "fetch");
  zeroMocks.memberList.mockReturnValue({ zeroReadRevokedAt: Date.now() });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for REST fallback row. */ () => expect(screen.getByText("Rest Alpha")).toBeTruthy());
  expect(membersSpy).toHaveBeenCalledTimes(1);
  expect(countsSpy.mock.calls.filter(/** Count only removed endpoint calls. */ ([url]) => String(url).includes("/tasks/counts"))).toHaveLength(0);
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

it("fails closed on 404 from the authorized member fallback", /** An incomplete replica cannot retain its rows after REST refuses access. */ async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError("Custom benchmark not found", 404),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [{ ...zeroMember(0, TASK_A, "alpha", "Stale Zero Alpha"), runReadiness: null }],
    partial: false,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for 404 banner. */ () => expect(screen.getByText(/Custom benchmark not found/i)).toBeTruthy());
  expect(screen.queryByText("Stale Zero Alpha")).toBeNull();
});

it("falls back to REST members when replica readiness is incomplete", /** Missing stored facts trigger the authorized member read. */ async () => {
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restMember(0, TASK_A, "alpha", "Fallback Alpha")],
    total: 1, limit: 500, offset: 0,
  });
  zeroMocks.memberList.mockReturnValue({
    items: [{ ...zeroMember(0, TASK_A, "alpha", "Zero Alpha"), runReadiness: null }],
    partial: false,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(/** Wait for REST fallback row. */ () => expect(screen.getByText("Fallback Alpha")).toBeTruthy());
  expect(membersSpy).toHaveBeenCalledTimes(1);
});

it("invalidates REST members on run settle without walking them while Zero answers", /** Settling a run group marks the fallback stale without a REST walk. */ async () => {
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
  await waitFor(/** Confirm the REST member cache was invalidated. */ () =>
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: customBenchmarkKeys.members("alice", BENCH_ID), exact: true }),
  );
  expect(membersSpy).not.toHaveBeenCalled();
});

it("retains Zero-backed MemberTable and unsaved order when switching from Tasks to Runs and back", /** Hiding Tasks preserves unsaved drag/reorder drafts without unmounting MemberTable. */ async () => {
  zeroMocks.memberList.mockImplementation(/** Yield undefined when disabled and rows when enabled. */ (_id?: string, enabled?: boolean) =>
    enabled === false
      ? undefined
      : { items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")], partial: false },
  );

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for Zero rows. */ () => expect(screen.getByText("Alpha Task")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  fireEvent.click(screen.getByRole("tab", { name: /^Runs/i }));
  fireEvent.click(screen.getByRole("tab", { name: /^Tasks/i }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
});

it("keeps unsaved order while incomplete replica facts fall back to REST", /** A missing fact gates selection until fresh member rows arrive. */ async () => {
  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold REST fallback open to verify gating. */ () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  const members = [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")];
  zeroMocks.memberList.mockReturnValue({ items: members, partial: false });
  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for replica rows. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  zeroMocks.memberList.mockReturnValue({ items: [{ ...members[0], runReadiness: null }, members[1]], partial: false });
  rerender(<QueryClientProvider client={client}><CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" /></QueryClientProvider>);
  await waitFor(/** Wait for the member fallback. */ () => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();
  resolveRest({ items: [restMember(0, TASK_A, "alpha", "Alpha Task", true), restMember(1, TASK_B, "beta", "Beta Task", false)], total: 2, limit: 500, offset: 0 });
  await waitFor(/** A fresh authorized row unlocks selection. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
});

it("preserves unsaved order and gates selection during a Zero disconnect fallback until REST settles", /** Disconnect keeps Zero rows mounted with selection gated until REST answers. */ async () => {
  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold REST fallback open to verify gating. */ () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    partial: false,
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

  let resolveFreshRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold fresh REST fallback open to verify gating. */ () => new Promise((resolve) => { resolveFreshRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")],
    partial: false,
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
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")],
    partial: false,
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

/** The task table's pager, which names the rows shown and how many there are. */
const pager = () => within(screen.getByRole("navigation", { name: "Benchmark task pages" }));

/** Render the detail page again after the mocked member list changes. */
function rerenderDetail(rerender: (ui: React.ReactElement) => void, client: QueryClient, view: "tasks" | "qa" = "tasks") {
  rerender(<QueryClientProvider client={client}><CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView={view} /></QueryClientProvider>);
}

it("shows the first member page read-only until the whole list arrives", /** Select, launch, reorder, remove, delete and Save wait for every member. */ async () => {
  const first = [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")];
  zeroMocks.memberList.mockReturnValue({ items: first, partial: true });
  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for the first page's rows. */ () => expect(screen.getByText("Beta Task")).toBeTruthy());
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.queryByTestId("launch")).toBeNull();
  expect(screen.queryByRole("button", { name: "Move beta up" })).toBeNull();
  expect(screen.queryByTitle("Drag beta to reorder")).toBeNull();
  // Remove and Delete live in the row's menu.
  expect(screen.queryByRole("button", { name: "Actions for beta" })).toBeNull();

  zeroMocks.memberList.mockReturnValue({ items: [...first, zeroMember(2, TASK_C, "gamma", "Gamma Task")], partial: false });
  rerenderDetail(rerender, client);
  await waitFor(/** The whole list unlocks selection. */ () => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("button", { name: "Move beta up" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Actions for beta" })).toBeTruthy();
});

it("shows no member total while the list is partial and the true total once whole", /** A first page's length is not the benchmark's size. */ async () => {
  const first = [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")];
  zeroMocks.memberList.mockReturnValue({ items: first, partial: true });
  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** The pager shows the rows without a total. */ () => expect(pager().getByText("1–2")).toBeTruthy());
  expect(pager().queryByText(/ of /)).toBeNull();

  zeroMocks.memberList.mockReturnValue({ items: [...first, zeroMember(2, TASK_C, "gamma", "Gamma Task")], partial: false });
  rerenderDetail(rerender, client);
  await waitFor(/** The whole list shows its total. */ () => expect(pager().getByText("1–3 of 3")).toBeTruthy());
});

it("keeps the whole member list on screen while a reconnect's first page arrives", /** The table never shrinks back to the first page. */ async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(/** Hold the disconnect's REST read open. */ () => new Promise(() => {}));
  const whole = [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task"), zeroMember(2, TASK_C, "gamma", "Gamma Task")];
  zeroMocks.memberList.mockReturnValue({ items: whole, partial: false });
  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for the whole list. */ () => expect(screen.getByRole("checkbox", { name: "Select Gamma Task" })).not.toBeDisabled());

  // The socket drops, then the reconnected view's first window lands before the rest.
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client);
  zeroMocks.memberList.mockReturnValue({ items: [whole[0]], partial: true });
  rerenderDetail(rerender, client);
  expect(screen.getByText("Gamma Task")).toBeTruthy();
  expect(pager().getByText("1–3 of 3")).toBeTruthy();

  zeroMocks.memberList.mockReturnValue({ items: whole, partial: false });
  rerenderDetail(rerender, client);
  await waitFor(/** The fresh whole list unlocks selection again. */ () => expect(screen.getByRole("checkbox", { name: "Select Gamma Task" })).not.toBeDisabled());
});

it("keeps a whole REST member list on screen while a reconnect's first page arrives", /** REST's list is kept like Zero's. */ async () => {
  const rows = [restMember(0, TASK_A, "alpha", "Alpha Task"), restMember(1, TASK_B, "beta", "Beta Task"), restMember(2, TASK_C, "gamma", "Gamma Task")];
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({ items: rows, total: 3, limit: 500, offset: 0 });
  zeroMocks.memberList.mockReturnValue(undefined);
  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for the REST list. */ () => expect(pager().getByText("1–3 of 3")).toBeTruthy());

  // Zero comes back, and its view's first window lands before the rest.
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(rerender, client);
  expect(screen.getByText("Gamma Task")).toBeTruthy();
  expect(pager().getByText("1–3 of 3")).toBeTruthy();
});

it("starts no Task QA chat from a kept member list until a fresh whole list confirms it", /** Task QA waits whenever the table's selection waits. */ async () => {
  navigation.search = "view=qa";
  qaMocks.access = { known: true, shown: true, needsPick: false, closed: false, failed: false };
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(/** Hold the disconnect's REST read open. */ () => new Promise(() => {}));
  const whole = [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task"), zeroMember(2, TASK_C, "gamma", "Gamma Task")];
  zeroMocks.memberList.mockReturnValue({ items: whole, partial: false });
  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="qa" />);
  await waitFor(/** The whole list is the catalog. */ () => expect(screen.getByTestId("qa-catalog")).toHaveTextContent("ready:3"));

  // The socket drops: the kept list shows while REST is read, then the reconnect's first page lands.
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client, "qa");
  expect(screen.getByTestId("qa-catalog")).toHaveTextContent("pending:0");
  zeroMocks.memberList.mockReturnValue({ items: [whole[0]], partial: true });
  rerenderDetail(rerender, client, "qa");
  expect(screen.getByTestId("qa-catalog")).toHaveTextContent("pending:0");

  zeroMocks.memberList.mockReturnValue({ items: whole, partial: false });
  rerenderDetail(rerender, client, "qa");
  await waitFor(/** The fresh whole list is the catalog again. */ () => expect(screen.getByTestId("qa-catalog")).toHaveTextContent("ready:3"));
});

it("shows Task QA the member read's error while a kept list waits for it", /** A failing REST read never leaves a new chat loading forever. */ async () => {
  navigation.search = "view=qa";
  qaMocks.access = { known: true, shown: true, needsPick: false, closed: false, failed: false };
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503),
  );
  const whole = [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")];
  zeroMocks.memberList.mockReturnValue({ items: whole, partial: false });
  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="qa" />);
  await waitFor(/** The whole list is the catalog. */ () => expect(screen.getByTestId("qa-catalog")).toHaveTextContent("ready:2"));

  // The socket drops and the REST read that would confirm the kept list fails.
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client, "qa");
  await waitFor(/** Task QA names the failure instead of loading. */ () => expect(screen.getByTestId("qa-catalog")).toHaveTextContent("pending:0:temporarily unavailable"));
});

it("reads run groups only once the tasks show", /** Only a later settle needs them, so the first read is the members. */ async () => {
  zeroMocks.memberList.mockReturnValue(ZERO_PENDING);
  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Wait for the loading table. */ () => expect(screen.getByText("loading…")).toBeTruthy());
  await act(/** Flush mount effects and the reads they start. */ async () => {});
  expect(runGroupsApi.fetchRunGroups).not.toHaveBeenCalled();

  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(rerender, client);
  await waitFor(/** The settle watcher opens once rows show. */ () => expect(runGroupsApi.fetchRunGroups).toHaveBeenCalled());
});
