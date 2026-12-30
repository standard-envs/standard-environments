import { hashKey, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { Component, StrictMode, type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { CustomBenchmarkDetail } from "@/app/(app)/benchmarks/custom/[id]/custom-benchmark-detail";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys, useMembersRefreshOnSettle } from "@/data/custom-benchmarks-hooks";
import { useCustomBenchmarkMembers } from "@/data/custom-benchmark-members-hooks";
import * as personNamesApi from "@/data/person-names-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { useRunGroups } from "@/data/run-groups-hooks";
import { createQueryClient } from "@/lib/query-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { observeQueryCacheRefusals } from "@/lib/zero-revocation-gate";
import type { ZeroCustomMember, ZeroCustomMemberForkFactRow, ZeroCustomMemberList } from "@/lib/zero-reads";

const zeroMocks = vi.hoisted(/** Create hoisted Zero read mocks for member fallback tests. */ () => ({
  memberList: vi.fn<
    (benchmarkId?: string, enabled?: boolean) => ZeroCustomMemberList | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined
  >(),
  memberForkFacts: vi.fn<
    (benchmarkId?: string, taskIds?: readonly string[], enabled?: boolean) => ZeroCustomMemberForkFactRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined
  >(),
  benchmark: vi.fn(),
  community: vi.fn(),
  personNames: vi.fn(),
}));

const navigation = vi.hoisted(/** Hold each test's benchmark query. */ () => ({ search: "view=tasks" }));
const paging = vi.hoisted(/** Allow paging tests to lower the page size without rendering 100 rows. */ () => ({ size: undefined as number | undefined }));

vi.mock("@/lib/zero-custom-members", /** Allow tests to lower DEFAULT_MEMBER_PAGE_SIZE cleanly. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-custom-members")>();
  return {
    ...actual,
    /** The real default page size unless a paging test lowered it. */
    get DEFAULT_MEMBER_PAGE_SIZE() { return paging.size ?? actual.DEFAULT_MEMBER_PAGE_SIZE; },
  };
});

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
    useZeroCustomMemberForkFacts: /** Forward visible fork-fact calls to mock. */ (...args: unknown[]) => zeroMocks.memberForkFacts(...(args as [])),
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
  paging.size = undefined;
  vi.restoreAllMocks();
  zeroMocks.memberList.mockReset();
  zeroMocks.memberForkFacts.mockReset();
  zeroMocks.memberForkFacts.mockReturnValue([]);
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
    ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), forkedFromDigest: "sha256:parent", forkFacts: undefined,
  }], partial: false });
  zeroMocks.memberForkFacts.mockReturnValue([{
    taskId: TASK_A, forkedFromDigest: "sha256:parent",
    forkFacts: { ready: true, sourceBenchmark: "Original", viewerOrigins: [] },
  }]);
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

it("completes the custom member list from Zero while visible fork facts are pending, then merges them cleanly", /** Pending fork facts stay distinct from known null and never trigger REST. */ () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  const fork = { ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), forkedFromDigest: "sha256:parent", forkFacts: undefined };
  zeroMocks.memberList.mockReturnValue({ items: [fork], partial: false });
  zeroMocks.memberForkFacts.mockReturnValue(ZERO_PENDING);
  const { result, rerender } = renderHook(/** Read members while fork facts hydrate separately. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
    wrapper: /** Supply a fresh query cache. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  expect(result.current.fromZero).toBe(true);
  expect(result.current.data?.[0].forkFactsPending).toBe(true);
  expect(result.current.data?.[0].task.sourceBenchmark).toBeUndefined();
  expect(result.current.data?.[0].task.forkOrigin).toBeUndefined();
  expect(membersSpy).not.toHaveBeenCalled();
  expect(zeroMocks.memberForkFacts).toHaveBeenLastCalledWith(BENCH_ID, [TASK_A], true);

  zeroMocks.memberForkFacts.mockReturnValue([{
    taskId: TASK_A, forkedFromDigest: "sha256:parent",
    forkFacts: { ready: true, sourceBenchmark: "acme/Original", viewerOrigins: [{ viewerId: "alice", origin: { version: 1, latest_version: 3, can_update: true } }] },
  }]);
  rerender();
  expect(result.current.fromZero).toBe(true);
  expect(result.current.data?.[0].forkFactsPending).toBeUndefined();
  expect(result.current.data?.[0].task).toMatchObject({ sourceBenchmark: "acme/Original", forkOrigin: { version: 1, latestVersion: 3, canUpdate: true } });

  zeroMocks.memberForkFacts.mockReturnValue([{
    taskId: TASK_A, forkedFromDigest: "sha256:parent",
    forkFacts: { ready: true, sourceBenchmark: "acme/Original", viewerOrigins: [{ viewerId: "alice", origin: null }] },
  }]);
  rerender();
  expect(result.current.data?.[0].forkFactsPending).toBeUndefined();
  expect(result.current.data?.[0].task).toMatchObject({ sourceBenchmark: "acme/Original", forkOrigin: null });
  expect(membersSpy).not.toHaveBeenCalled();
});

it("renders pending fork facts as ellipsis rather than no-origin dash and updates visible fork ids on page switch", /** Paging subscribes to the new page's fork ids only. */ async () => {
  paging.size = 2;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  const rows = Array.from({ length: 4 }, /** Build 4 fork rows spanning two 2-row pages. */ (_, ordinal) => ({
    ...zeroMember(ordinal, `22222222-2222-4222-8222-${String(ordinal).padStart(12, "0")}`, `task-${ordinal}`, `Task ${ordinal}`),
    forkedFromDigest: "sha256:parent",
    forkFacts: undefined,
  }));
  zeroMocks.memberList.mockReturnValue({ items: rows, partial: false });
  zeroMocks.memberForkFacts.mockReturnValue(ZERO_PENDING);

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Confirm first page renders immediately while fork facts are pending. */ () => expect(screen.getByText("Task 0")).toBeTruthy());
  expect(membersSpy).not.toHaveBeenCalled();
  expect(zeroMocks.memberForkFacts).toHaveBeenLastCalledWith(BENCH_ID, [rows[0].taskId, rows[1].taskId], true);
  const firstRow = screen.getByText("Task 0").closest("tr")!;
  expect(within(firstRow).getAllByRole("cell")[2]).toHaveTextContent(/^…$/);
  expect(within(firstRow).getAllByRole("cell")[2]).not.toHaveTextContent("—");

  // Switching to page 2 subscribes only to page 2's fork task ids.
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(/** Confirm page 2 renders and fork facts request narrows to page 2's two ids. */ () => {
    expect(screen.getByText("Task 2")).toBeTruthy();
    expect(zeroMocks.memberForkFacts).toHaveBeenLastCalledWith(
      BENCH_ID,
      [rows[2].taskId, rows[3].taskId],
      true,
    );
  });
});

it("fails closed on memberForkFacts revocation without retaining stale Zero members", /** Revocation on visible fork facts clears already-retained Zero rows before REST resolves. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const fork = { ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), forkedFromDigest: "sha256:parent", forkFacts: undefined };
  zeroMocks.memberList.mockReturnValue({ items: [fork], partial: false });
  zeroMocks.memberForkFacts.mockReturnValue([{
    taskId: TASK_A, forkedFromDigest: "sha256:parent",
    forkFacts: { ready: true, sourceBenchmark: "acme/Original", viewerOrigins: [{ viewerId: "alice", origin: { version: 1, latest_version: 2, can_update: true } }] },
  }]);
  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const rest = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold post-revocation REST check open so stale Zero rows must clear before REST answers. */ () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  const { result, rerender } = renderHook(/** Read members, then revoke only memberForkFacts. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
    wrapper: /** Supply a fresh query cache. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  expect(result.current.fromZero).toBe(true);
  expect(result.current.data?.[0]?.task.title).toBe("Alpha Task");
  expect(rest).not.toHaveBeenCalled();

  zeroMocks.memberForkFacts.mockReturnValue({ zeroReadRevokedAt: Date.now() });
  rerender();
  await waitFor(/** Confirm fresh REST started while retained Zero rows are immediately hidden. */ () => expect(rest).toHaveBeenCalledTimes(1));
  expect(result.current.data).toBeUndefined();
  expect(result.current.isPending).toBe(true);

  act(/** Deliver authorized REST recovery. */ () => {
    resolveRest({ items: [restMember(0, TASK_A, "alpha", "Rest Alpha")], total: 1, limit: 500, offset: 0 });
  });
  await waitFor(/** Wait for authorized REST recovery. */ () => expect(result.current.data?.[0]?.task.title).toBe("Rest Alpha"));
  expect(result.current.fromZero).toBe(false);
  expect(rest).toHaveBeenCalledTimes(1);
});

it("retains the displayed complete Zero list when pending fork facts fall back to REST, keeping unsaved edits mounted", /** A fresh visit whose visible fork facts time out or come back incomplete must not unmount MemberTable. */ async () => {
  const alpha = { ...zeroMember(0, TASK_A, "alpha", "Alpha Task"), forkedFromDigest: "sha256:parent", forkFacts: undefined };
  const beta = { ...zeroMember(1, TASK_B, "beta", "Beta Task"), forkedFromDigest: "sha256:parent", forkFacts: undefined };
  zeroMocks.memberList.mockReturnValue({ items: [alpha, beta], partial: false });
  zeroMocks.memberForkFacts.mockReturnValue(ZERO_PENDING);

  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    /** Hold REST fallback open to verify retained rows keep MemberTable mounted. */ () => new Promise((resolve) => { resolveRest = resolve; }),
  );

  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(/** Confirm complete Zero list rendered while fork facts are pending. */ () => expect(screen.getByText("Alpha Task")).toBeTruthy());
  expect(membersSpy).not.toHaveBeenCalled();

  // User starts an unsaved local reorder while fork facts are still pending.
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  // Fork facts hit the 3s deadline (undefined) -> REST fallback starts.
  zeroMocks.memberForkFacts.mockReturnValue(undefined);
  rerender(<QueryClientProvider client={client}><CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" /></QueryClientProvider>);

  await waitFor(/** Confirm REST fallback started while MemberTable stayed mounted with unsaved order. */ () => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  const betaRow = screen.getByText("Beta Task").closest("tr")!;
  expect(within(betaRow).getAllByRole("cell")[2]).toHaveTextContent(/^…$/);

  // Once REST resolves, authoritative fork facts replace pending ellipsis while keeping the unsaved order.
  act(/** Deliver authoritative REST fallback rows. */ () => {
    resolveRest({
      items: [
        { ...restMember(0, TASK_A, "alpha", "Alpha Task"), task: { ...restMember(0, TASK_A, "alpha", "Alpha Task").task, isFork: true, sourceBenchmark: "acme/suite-a" } },
        { ...restMember(1, TASK_B, "beta", "Beta Task"), task: { ...restMember(1, TASK_B, "beta", "Beta Task").task, isFork: true, sourceBenchmark: "acme/suite-b" } },
      ],
      total: 2, limit: 500, offset: 0,
    });
  });
  await waitFor(/** Confirm REST source benchmark rendered without losing unsaved order. */ () => expect(within(screen.getByText("Beta Task").closest("tr")!).getAllByRole("cell")[2]).toHaveTextContent(/^suite-b$/));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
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
  const rounds = customBenchmarkKeys.rounds("alice", BENCH_ID);
  const otherViewer = customBenchmarkKeys.rounds("bob", BENCH_ID);
  const cancel = vi.spyOn(client, "cancelQueries");
  for (const key of [rounds, otherViewer]) {
    client.setQueryData(key, { items: [], total: 0, unattributedFailures: new Map(), scoresUpdating: false, scoresStale: false });
  }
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
  expect(cancel).toHaveBeenCalledWith({ queryKey: rounds, exact: true });
  expect(client.getQueryState(rounds)?.isInvalidated).toBe(true);
  expect(client.getQueryState(otherViewer)?.isInvalidated).toBe(false);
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

/** One page holding a single run group with *running* trials in flight. */
function oneGroup(running: number) {
  const progress = { queuedCount: 0, runningCount: running, succeededCount: 1 - running, failedCount: 0, cancelledCount: 0 };
  return { items: [{ groupId: "grp-1", benchmarkId: BENCH_ID, progress } as unknown as runGroupsApi.RunGroup], total: 1, limit: 50, offset: 0 };
}

it("reads run groups on Run scores only once the header shows, and never beside a refused one", /** A refused reread keeps the cached header, so the error decides. */ async () => {
  navigation.search = "view=scores";
  let showHeader: (header: customBenchmarksApi.CustomBenchmark) => void = () => {};
  const header = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockReturnValue(new Promise((resolve) => { showHeader = resolve; }));
  const { client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="scores" />);
  await act(/** Flush mount effects and the reads they start. */ async () => {});
  expect(runGroupsApi.fetchRunGroups).not.toHaveBeenCalled();

  await act(/** Answer the header read. */ async () => showHeader(benchmarkHeader(3)));
  await waitFor(/** The settle watcher opens with the header. */ () => expect(runGroupsApi.fetchRunGroups).toHaveBeenCalledTimes(1));

  header.mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("forbidden", 403));
  expect(screen.getByText("My Custom Bench")).toBeTruthy();
  await act(/** Reread everything as access is withdrawn. */ () => client.refetchQueries({ queryKey: customBenchmarkKeys.all("alice") }));
  await waitFor(/** The page drops the withdrawn header. */ () => expect(screen.queryByText("My Custom Bench")).toBeNull());
  // Review finding (this refetch may match nothing), shown invalid: with the gate on the cached header, the count below is 2.
  await act(/** Ask for the groups again. */ () => client.refetchQueries({ queryKey: ["run-groups"], type: "active" }));
  expect(runGroupsApi.fetchRunGroups).toHaveBeenCalledTimes(1);
});

it("rereads Task QA's members when a group settles after a baseline that waited for the header", /** Task QA holds members while the header is still loading. */ async () => {
  navigation.search = "view=qa";
  qaMocks.access = { known: true, shown: true, needsPick: false, closed: false, failed: false };
  let showHeader: (header: customBenchmarksApi.CustomBenchmark) => void = () => {};
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockReturnValue(new Promise((resolve) => { showHeader = resolve; }));
  const members = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({ items: [restMember(0, TASK_A, "alpha", "Alpha Task")], total: 1, limit: 500, offset: 0 });
  const groups = vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(oneGroup(1));
  const { client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="qa" />);
  await waitFor(/** Members load ahead of the header. */ () => expect(members).toHaveBeenCalledTimes(1));
  expect(groups).not.toHaveBeenCalled();

  await act(/** Answer the header read. */ async () => showHeader(benchmarkHeader(1)));
  await waitFor(/** The baseline read sees the group running. */ () => expect(groups).toHaveBeenCalledTimes(1));
  expect(screen.getByTestId("qa-catalog")).toHaveTextContent("ready:1");
  expect(members).toHaveBeenCalledTimes(1);
  groups.mockResolvedValue(oneGroup(0));
  await act(/** The group settles. */ () => client.refetchQueries({ queryKey: ["run-groups"] }));
  await waitFor(/** Its settling rereads the members once. */ () => expect(members).toHaveBeenCalledTimes(2));
});

const BENCH_B = "11111111-1111-4111-8111-111111111112";

/** Drain microtasks, await *key* settling idle via cache event (no polling), and flush notifyManager's batch. */
async function flushAsync(client?: QueryClient, key?: readonly unknown[]) {
  await act(/** Flush pending microtasks so newly triggered fetches enter the cache. */ async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
  if (client && key) {
    const query = client.getQueryCache().find({ queryKey: key, exact: true });
    if (query && query.state.fetchStatus !== "idle") {
      await new Promise<void>((resolve) => {
        const stop = client.getQueryCache().subscribe(/** Wake once this query settles idle. */ (event) => {
          if (event.query === query && query.state.fetchStatus === "idle") {
            stop();
            resolve();
          }
        });
      });
    }
  }
  await act(/** Flush notifyManager's single queued zero-delay batch into React. */ async () => {
    await Promise.resolve();
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

/** Create a manually settled deferred promise for held REST member page walks. */
function deferredPage() {
  let resolve!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<customBenchmarksApi.CustomBenchmarkMemberPage>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

it("keeps prior REST members pending across a partial reconnect handoff back to REST under production defaults (disjoint confirm)", /** Production QueryClient defaults must refetch and keep selection and earlier launcher picks gated until fresh REST settles. */ async () => {
  const client = createQueryClient();
  const initial = [restMember(0, TASK_A, "alpha", "Alpha Task"), restMember(1, TASK_B, "beta", "Beta Task")];
  const confirm = deferredPage();
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: initial, total: 2, limit: 500, offset: 0 })
    .mockImplementationOnce(/** Hold the post-partial REST confirmation walk open. */ () => confirm.promise);
  zeroMocks.memberList.mockReturnValue(undefined);

  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await flushAsync();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled();
  expect(membersSpy).toHaveBeenCalledTimes(1);

  // Pick a task before reconnect so the launcher mounts and becomes visible.
  fireEvent.click(screen.getByRole("checkbox", { name: "Select Alpha Task" }));
  expect(screen.getByTestId("launch").closest("[hidden]")).toBeNull();
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({ count: "1/2" });

  // Zero reconnects with a partial first page: kept REST list stays editable, while selection and launch wait.
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(rerender, client);
  expect(pager().getByText("1–2 of 2")).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.getByTestId("launch").closest("[hidden]")).not.toBeNull();
  expect(screen.getByRole("button", { name: "Move beta up" })).toBeTruthy();
  expect(membersSpy).toHaveBeenCalledTimes(1);

  // Zero hands back to REST before delivering a whole list: fresh REST must start under staleTime: 30_000 and stay gated.
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client);
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.getByTestId("launch").closest("[hidden]")).not.toBeNull();

  // Manual setQueryData must not unlock pending REST rows before the real server response arrives.
  await act(/** Write manual cache data while the real confirming walk is still in flight. */ async () => {
    client.setQueryData(customBenchmarkKeys.members("alice", BENCH_ID), initial);
  });
  await flushAsync();
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByTestId("launch").closest("[hidden]")).not.toBeNull();

  // Disjoint confirmation replaces the list, prunes the stale earlier pick, unlocks selection, and makes no extra fetch.
  confirm.resolve({ items: [restMember(0, TASK_C, "gamma", "Gamma Task")], total: 1, limit: 500, offset: 0 });
  await flushAsync();
  expect(screen.getByRole("checkbox", { name: "Select Gamma Task" })).not.toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled();
  expect(screen.queryByRole("checkbox", { name: "Select Alpha Task" })).toBeNull();
  expect(screen.getByTestId("launch").closest("[hidden]")).not.toBeNull();
  expect(membersSpy).toHaveBeenCalledTimes(2);
});

it("unlocks unchanged confirmation, preserves earlier pick, and gates Task QA across partial handoff without extra fetch", /** Identical confirming rows increment real server success count and unlock launcher and Task QA. */ async () => {
  const client = createQueryClient();
  const initial = [restMember(0, TASK_A, "alpha", "Alpha Task"), restMember(1, TASK_B, "beta", "Beta Task")];
  const confirm = deferredPage();
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: initial, total: 2, limit: 500, offset: 0 })
    .mockImplementationOnce(/** Hold unchanged confirming walk open. */ () => confirm.promise);
  zeroMocks.memberList.mockReturnValue(undefined);

  // Tasks view: earlier pick stays hidden until unchanged confirmation arrives, then re-enables launcher.
  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await flushAsync();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select Alpha Task" }));
  expect(screen.getByTestId("launch").closest("[hidden]")).toBeNull();

  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(rerender, client);
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client);
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByTestId("launch").closest("[hidden]")).not.toBeNull();

  confirm.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha Task"), restMember(1, TASK_B, "beta", "Beta Task")], total: 2, limit: 500, offset: 0 });
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).not.toBeDisabled();
  expect(screen.getByTestId("launch").closest("[hidden]")).toBeNull();
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({ count: "1/2" });
  expect(membersSpy).toHaveBeenCalledTimes(2);

  // Task QA view on a fresh production QueryClient stays pending:0 across partial and handoff until confirmed.
  cleanup();
  navigation.search = "view=qa";
  qaMocks.access = { known: true, shown: true, needsPick: false, closed: false, failed: false };
  const qaClient = createQueryClient();
  const qaConfirm = deferredPage();
  membersSpy.mockReset();
  membersSpy
    .mockResolvedValueOnce({ items: initial, total: 2, limit: 500, offset: 0 })
    .mockImplementationOnce(/** Hold Task QA confirming walk open. */ () => qaConfirm.promise);
  zeroMocks.memberList.mockReturnValue(undefined);

  const qa = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="qa" />, qaClient);
  await flushAsync();
  expect(screen.getByTestId("qa-catalog")).toHaveTextContent("ready:2");

  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(qa.rerender, qaClient, "qa");
  expect(screen.getByTestId("qa-catalog")).toHaveTextContent("pending:0");

  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(qa.rerender, qaClient, "qa");
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(screen.getByTestId("qa-catalog")).toHaveTextContent("pending:0");

  qaConfirm.resolve({ items: initial, total: 2, limit: 500, offset: 0 });
  await flushAsync();
  expect(screen.getByTestId("qa-catalog")).toHaveTextContent("ready:2");
  expect(membersSpy).toHaveBeenCalledTimes(2);
});

it("keeps partial-retained REST rows gated and editable on 503 then unlocks on Retry (retry: false)", /** Transient 503 with retry: false preserves edits, gates selection/launch/Task QA, and recovers on Retry. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const initial = [restMember(0, TASK_A, "alpha", "Alpha Task"), restMember(1, TASK_B, "beta", "Beta Task")];
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: initial, total: 2, limit: 500, offset: 0 })
    .mockRejectedValueOnce(new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503))
    .mockResolvedValueOnce({ items: initial, total: 2, limit: 500, offset: 0 });
  zeroMocks.memberList.mockReturnValue(undefined);

  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await flushAsync();
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(rerender, client);
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client);
  await flushAsync();

  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(screen.getByText(/temporarily unavailable/i)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.queryByTestId("launch")).toBeNull();

  const alert = screen.getByText(/temporarily unavailable/i).closest<HTMLElement>("[role='alert']");
  fireEvent.click(within(alert!).getByRole("button", { name: "Retry" }));
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(3);
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled();
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  // Task QA also surfaces the 503 error while keeping the catalog pending under retry: false.
  cleanup();
  navigation.search = "view=qa";
  qaMocks.access = { known: true, shown: true, needsPick: false, closed: false, failed: false };
  const qaClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  membersSpy.mockReset();
  membersSpy
    .mockResolvedValueOnce({ items: initial, total: 2, limit: 500, offset: 0 })
    .mockRejectedValueOnce(new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503));
  zeroMocks.memberList.mockReturnValue(undefined);
  const qa = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="qa" />, qaClient);
  await flushAsync();
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(qa.rerender, qaClient, "qa");
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(qa.rerender, qaClient, "qa");
  await flushAsync();
  expect(screen.getByTestId("qa-catalog")).toHaveTextContent("pending:0:temporarily unavailable");
  expect(membersSpy).toHaveBeenCalledTimes(2);
});

it("records production default retry attempts on confirming 503 and stays gated until Retry succeeds", /** Production createQueryClient retries 503 once (2 confirming attempts) before surfacing the error while staying gated. */ async () => {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retryDelay: 0 } });
  const initial = [restMember(0, TASK_A, "alpha", "Alpha Task")];
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: initial, total: 1, limit: 500, offset: 0 })
    .mockRejectedValueOnce(new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503))
    .mockRejectedValueOnce(new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503))
    .mockResolvedValueOnce({ items: initial, total: 1, limit: 500, offset: 0 });
  zeroMocks.memberList.mockReturnValue(undefined);

  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await flushAsync();
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(rerender, client);
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client);
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));

  // 1 initial + 2 confirming attempts (initial + 1 production retry) = 3 calls.
  expect(membersSpy).toHaveBeenCalledTimes(3);
  expect(screen.getByText(/temporarily unavailable/i)).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();

  const alert = screen.getByText(/temporarily unavailable/i).closest<HTMLElement>("[role='alert']");
  fireEvent.click(within(alert!).getByRole("button", { name: "Retry" }));
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(4);
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled();
});

it("fails closed on confirming 403 and keeps rows masked across a subsequent 503 under production createQueryClient", /** A 403 drops cached REST rows without retry, and a later 503 cannot resurrect them. */ async () => {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retryDelay: 0 } });
  const initial = [restMember(0, TASK_A, "alpha", "Alpha Task")];
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: initial, total: 1, limit: 500, offset: 0 })
    .mockRejectedValueOnce(new customBenchmarksApi.CustomBenchmarkRequestError("Forbidden", 403))
    .mockRejectedValueOnce(new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503))
    .mockRejectedValueOnce(new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503));
  zeroMocks.memberList.mockReturnValue(undefined);

  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await flushAsync();
  expect(screen.getByText("Alpha Task")).toBeTruthy();

  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  rerenderDetail(rerender, client);
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client);
  await flushAsync();

  // Production retry skips 403 (0 retries -> 2 total calls) and drops cached rows immediately.
  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(screen.getByText(/Forbidden/i)).toBeTruthy();
  expect(screen.queryByText("Alpha Task")).toBeNull();
  expect(screen.queryByRole("checkbox", { name: "Select Alpha Task" })).toBeNull();

  // Retry hits 503 (1 initial + 1 production retry = 2 more calls): rows stay masked.
  const forbiddenAlert = screen.getByText(/Forbidden/i).closest<HTMLElement>("[role='alert']");
  fireEvent.click(within(forbiddenAlert!).getByRole("button", { name: "Retry" }));
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));
  expect(membersSpy).toHaveBeenCalledTimes(4);
  expect(screen.getByText(/temporarily unavailable/i)).toBeTruthy();
  expect(screen.queryByText("Alpha Task")).toBeNull();
  expect(screen.queryByRole("checkbox", { name: "Select Alpha Task" })).toBeNull();
});

it("handles zero-before-REST, live whole-Zero takeover during held confirm, and partial-to-whole with no extra fetch", /** Whole Zero replaces held confirming REST immediately and partial-to-whole never refetches REST. */ async () => {
  const client = createQueryClient();
  const confirm = deferredPage();
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: [restMember(0, TASK_A, "alpha", "Rest Alpha")], total: 1, limit: 500, offset: 0 })
    .mockImplementationOnce(/** Hold second REST walk open for live Zero takeover. */ () => confirm.promise);
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha v1")], partial: false });

  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await flushAsync();
  expect(screen.getByRole("checkbox", { name: "Select Zero Alpha v1" })).not.toBeDisabled();
  expect(membersSpy).not.toHaveBeenCalled();

  // Disconnect -> REST settles (call #1), clearing retainedZero.
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client);
  await flushAsync();
  expect(screen.getByRole("checkbox", { name: "Select Rest Alpha" })).not.toBeDisabled();
  expect(membersSpy).toHaveBeenCalledTimes(1);

  // Reconnect partial -> handoff back to REST (call #2 held): stays pending.
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha v2")], partial: true });
  rerenderDetail(rerender, client);
  zeroMocks.memberList.mockReturnValue(undefined);
  rerenderDetail(rerender, client);
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("checkbox", { name: "Select Rest Alpha" })).toBeDisabled();

  // Live whole Zero arrives while call #2 is still in flight: immediately unlocks live Zero rows.
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_B, "beta", "Zero Beta Live")], partial: false });
  rerenderDetail(rerender, client);
  await flushAsync();
  expect(screen.getByRole("checkbox", { name: "Select Zero Beta Live" })).not.toBeDisabled();
  expect(membersSpy).toHaveBeenCalledTimes(2);

  // Resolving the earlier held REST walk afterwards leaves live Zero in place with no extra fetch.
  confirm.resolve({ items: [restMember(0, TASK_A, "alpha", "Late Rest Alpha")], total: 1, limit: 500, offset: 0 });
  await flushAsync();
  expect(screen.getByRole("checkbox", { name: "Select Zero Beta Live" })).not.toBeDisabled();
  expect(membersSpy).toHaveBeenCalledTimes(2);

  // Separate check: REST -> partial -> whole Zero directly makes 0 extra REST calls.
  cleanup();
  const directClient = createQueryClient();
  membersSpy.mockReset();
  membersSpy.mockResolvedValueOnce({ items: [restMember(0, TASK_A, "alpha", "Rest Alpha")], total: 1, limit: 500, offset: 0 });
  zeroMocks.memberList.mockReturnValue(undefined);
  const direct = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, directClient);
  await flushAsync();
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")], partial: true });
  rerenderDetail(direct.rerender, directClient);
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")], partial: false });
  rerenderDetail(direct.rerender, directClient);
  await flushAsync();
  expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).not.toBeDisabled();
  expect(membersSpy).toHaveBeenCalledTimes(1);
});

it("deduplicates an already in-flight REST walk across partial handoff and advances baseline on mid-partial completion", /** In-flight REST dedupes without duplicate fetch, while a pre-handoff completion still requires post-handoff confirmation. */ async () => {
  const client = createQueryClient();
  const initial = [restMember(0, TASK_A, "alpha", "Alpha v1")];
  const inflight = deferredPage();
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: initial, total: 1, limit: 500, offset: 0 })
    .mockImplementationOnce(/** Hold walk #2 across partial and handoff to verify deduplication. */ () => inflight.promise);
  zeroMocks.memberList.mockReturnValue(undefined);

  const { result, rerender } = renderHook(/** Observe hook readiness across concurrent walks. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
    wrapper: /** Supply production QueryClient. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await flushAsync();
  expect(result.current.restFallbackPending).toBe(false);
  expect(membersSpy).toHaveBeenCalledTimes(1);

  // Ordinary background refresh via invalidation is NOT gated and starts walk #2.
  void client.invalidateQueries({ queryKey: customBenchmarkKeys.members("alice", BENCH_ID), exact: true });
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(result.current.restFallbackPending).toBe(false);

  // Zero emits partial while walk #2 is still in flight, then hands back to REST: dedupes onto walk #2 (no 3rd call).
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Zero")], partial: true });
  rerender();
  expect(result.current.restFallbackPending).toBe(true);
  zeroMocks.memberList.mockReturnValue(undefined);
  rerender();
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(result.current.restFallbackPending).toBe(true);

  inflight.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha v2")], total: 1, limit: 500, offset: 0 });
  await flushAsync();
  expect(result.current.restFallbackPending).toBe(false);
  expect(result.current.data?.[0]?.task.title).toBe("Alpha v2");
  expect(membersSpy).toHaveBeenCalledTimes(2);

  // Now start walk #3 before partial, resolve it DURING partial, then hand back to REST: walk #4 must confirm.
  const midPartial = deferredPage();
  const postHandoff = deferredPage();
  membersSpy
    .mockImplementationOnce(/** Walk #3 completes mid-partial. */ () => midPartial.promise)
    .mockImplementationOnce(/** Walk #4 confirms after handoff. */ () => postHandoff.promise);
  void client.invalidateQueries({ queryKey: customBenchmarkKeys.members("alice", BENCH_ID), exact: true });
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(3);

  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Zero")], partial: true });
  rerender();
  midPartial.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha v3 mid-partial")], total: 1, limit: 500, offset: 0 });
  await flushAsync();
  expect(result.current.restFallbackPending).toBe(true);

  zeroMocks.memberList.mockReturnValue(undefined);
  rerender();
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(4);
  expect(result.current.restFallbackPending).toBe(true);

  postHandoff.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha v4 confirmed")], total: 1, limit: 500, offset: 0 });
  await flushAsync();
  expect(result.current.restFallbackPending).toBe(false);
  expect(result.current.data?.[0]?.task.title).toBe("Alpha v4 confirmed");
  expect(membersSpy).toHaveBeenCalledTimes(4);
});

it("preserves viewer/benchmark isolation, inactive-tab gating, and empty lists across partial handoff", /** Scope switches clear pendingRest, inactive tabs stay gated without fetching, and empty lists confirm cleanly. */ async () => {
  const client = createQueryClient();
  const confirm = deferredPage();
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: [], total: 0, limit: 500, offset: 0 })
    .mockImplementationOnce(/** Hold confirming walk for empty-to-nonempty transition. */ () => confirm.promise)
    .mockResolvedValueOnce({ items: [restMember(0, TASK_B, "beta", "Bench B")], total: 1, limit: 500, offset: 0 })
    .mockResolvedValueOnce({ items: [restMember(0, TASK_C, "gamma", "Bob Bench")], total: 1, limit: 500, offset: 0 });
  zeroMocks.memberList.mockReturnValue(undefined);

  let viewer = "alice";
  let benchmarkId = BENCH_ID;
  let enabled = true;
  const { result, rerender } = renderHook(/** Drive scope, tab enabled, and empty-list transitions. */ () => useCustomBenchmarkMembers(viewer, benchmarkId, enabled), {
    wrapper: /** Supply production QueryClient. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await flushAsync();
  expect(result.current.data).toEqual([]);
  expect(result.current.restFallbackPending).toBe(false);

  // Empty REST list kept during partial, then tab becomes inactive (enabled: false): 0 fetches while hidden, stays gated.
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha")], partial: true });
  rerender();
  expect(result.current.restFallbackPending).toBe(true);
  enabled = false;
  zeroMocks.memberList.mockReturnValue(undefined);
  rerender();
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(1);
  expect(result.current.restFallbackPending).toBe(true);

  // Re-enabling the tab starts confirming REST walk #2 and stays gated until it confirms.
  enabled = true;
  rerender();
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(2);
  expect(result.current.restFallbackPending).toBe(true);

  // Benchmark switch clears pendingRest immediately and never gates the new benchmark.
  benchmarkId = BENCH_B;
  rerender();
  await flushAsync();
  expect(result.current.restFallbackPending).toBe(false);
  expect(result.current.data?.[0]?.task.title).toBe("Bench B");

  // Viewer switch clears pendingRest immediately and isolates viewers even on one QueryClient.
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_B, "beta", "Bench B")], partial: true });
  rerender();
  expect(result.current.restFallbackPending).toBe(true);
  viewer = "bob";
  zeroMocks.memberList.mockReturnValue(undefined);
  rerender();
  await flushAsync();
  expect(result.current.restFallbackPending).toBe(false);
  expect(result.current.data?.[0]?.task.title).toBe("Bob Bench");

  confirm.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha Confirmed")], total: 1, limit: 500, offset: 0 });
  await flushAsync();
});

/** Minimal error boundary used to test abandoned renders without noisy uncaught errors. */
class TestErrorBoundary extends Component<{ children: ReactNode }, { caught: boolean }> {
  /** Initialize unthrown boundary state. */
  constructor(props: { children: ReactNode }) {
    super(props);
    this.state = { caught: false };
  }
  /** Mark boundary caught on child render throw. */
  static getDerivedStateFromError() {
    return { caught: true };
  }
  /** Render fallback text once a child render aborts. */
  render() {
    return this.state.caught ? <span data-testid="abandoned">caught</span> : this.props.children;
  }
}

it("attaches no render-time QueryCache listener on abandoned render and cleans up under StrictMode", /** Render-time subscribe red control: abandoned renders attach 0 listeners and StrictMode unmount cleans up to 0. */ async () => {
  const client = createQueryClient();
  observeQueryCacheRefusals(client);
  const cache = client.getQueryCache();
  const realSubscribe = cache.subscribe.bind(cache);
  let subscribes = 0;
  let active = 0;
  vi.spyOn(cache, "subscribe").mockImplementation(/** Track active QueryCache listener count. */ (listener) => {
    subscribes += 1;
    active += 1;
    const unsub = realSubscribe(listener);
    let cleaned = false;
    return /** Decrement active listener count once on cleanup. */ () => {
      if (!cleaned) {
        cleaned = true;
        active -= 1;
      }
      unsub();
    };
  });
  const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(/** Silence React ErrorBoundary log for intentional throw. */ () => {});
  zeroMocks.memberList.mockReturnValue(undefined);
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restMember(0, TASK_A, "alpha", "Alpha Task")],
    total: 1,
    limit: 500,
    offset: 0,
  });

  /** Call hook and throw before commit to exercise abandoned render safety. */
  function AbandoningReader(): ReactNode {
    useCustomBenchmarkMembers("alice", BENCH_ID);
    throw new Error("abandoned render");
  }
  const abandoned = render(
    <QueryClientProvider client={client}>
      <TestErrorBoundary>
        <AbandoningReader />
      </TestErrorBoundary>
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("abandoned")).toHaveTextContent("caught");
  expect(subscribes).toBe(0);
  expect(active).toBe(0);
  abandoned.unmount();
  consoleErrorSpy.mockRestore();

  // StrictMode mount -> settle -> partial -> handoff -> identical confirm -> unmount leaves 0 active listeners.
  const confirm = deferredPage();

  /** Observe hook readiness under StrictMode. */
  function StrictProbe() {
    const m = useCustomBenchmarkMembers("alice", BENCH_ID);
    return <span data-testid="strict-state">{`${m.restFallbackPending}|${m.data?.length ?? 0}`}</span>;
  }
  const view = render(
    <StrictMode>
      <QueryClientProvider client={client}>
        <StrictProbe />
      </QueryClientProvider>
    </StrictMode>,
  );
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));
  expect(screen.getByTestId("strict-state")).toHaveTextContent("false|1");
  expect(active).toBe(1);

  const callsBeforePartial = membersSpy.mock.calls.length;
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha Task")], partial: true });
  view.rerender(
    <StrictMode>
      <QueryClientProvider client={client}>
        <StrictProbe />
      </QueryClientProvider>
    </StrictMode>,
  );
  membersSpy.mockImplementationOnce(/** Hold StrictMode confirming walk open. */ () => confirm.promise);
  zeroMocks.memberList.mockReturnValue(undefined);
  view.rerender(
    <StrictMode>
      <QueryClientProvider client={client}>
        <StrictProbe />
      </QueryClientProvider>
    </StrictMode>,
  );
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(callsBeforePartial + 1);
  expect(screen.getByTestId("strict-state")).toHaveTextContent("true|1");

  confirm.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha Task")], total: 1, limit: 500, offset: 0 });
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));
  expect(screen.getByTestId("strict-state")).toHaveTextContent("false|1");

  view.unmount();
  expect(active).toBe(0);
});

it("retains no per-hash Map entries after real REST success and cache eviction while QueryClient survives", /** Eviction hash-retention control: captures Map.prototype.set for the member key hash and verifies .has(targetHash) after eviction. */ async () => {
  const client = createQueryClient();
  observeQueryCacheRefusals(client);
  const membersKey = customBenchmarkKeys.members("alice", BENCH_ID);
  const targetHash = hashKey(membersKey);
  zeroMocks.memberList.mockReturnValue(undefined);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restMember(0, TASK_A, "alpha", "Alpha Task")],
    total: 1,
    limit: 500,
    offset: 0,
  });

  const candidateMaps = new Set<Map<unknown, unknown>>();
  const origSet = Map.prototype.set;
  /** Capture Map instances receiving *targetHash* so eviction retention can be checked without production exports. */
  function trackedSet(this: Map<unknown, unknown>, k: unknown, v: unknown) {
    if (k === targetHash) candidateMaps.add(this);
    return origSet.call(this, k, v);
  }
  Map.prototype.set = trackedSet;
  try {
    const view = renderHook(/** Populate real REST success then evict and unmount while client survives. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
      wrapper: /** Supply surviving QueryClient. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    });
    await flushAsync(client, membersKey);
    expect(view.result.current.data).toHaveLength(1);
    expect([...candidateMaps].some(/** Confirm capture observed a Map holding targetHash before eviction. */ (m) => m.has(targetHash))).toBe(true);

    await act(/** Evict the member query from the surviving QueryClient. */ async () => {
      client.removeQueries({ queryKey: membersKey, exact: true });
    });
    view.unmount();
    const stillRetained = [...candidateMaps].filter(/** Count candidate maps still containing targetHash after eviction. */ (m) => m.has(targetHash));
    expect(stillRetained).toHaveLength(0);
  } finally {
    Map.prototype.set = origSet;
  }
});

it("resets count across A->B->A re-entry, rejects unrelated/removed/late unlocks, supports shared readers and keyed remount", /** Verifies A->B->A re-entry baseline, shared-reader notification + cleanup, and ViewerQueryClient keyed remount isolation. */ async () => {
  const client = createQueryClient();
  observeQueryCacheRefusals(client);
  const cache = client.getQueryCache();
  const benchBKey = customBenchmarkKeys.members("alice", BENCH_B);
  const benchBHash = hashKey(benchBKey);
  let benchBNonManualSuccesses = 0;
  const stopBenchBProbe = cache.subscribe(/** Count non-manual cache successes for BENCH_B without disturbing hook listener counts. */ (event) => {
    if (event.type === "updated" && event.action.type === "success" && !event.action.manual && event.query.queryHash === benchBHash) {
      benchBNonManualSuccesses += 1;
    }
  });
  const realSubscribe = cache.subscribe.bind(cache);
  let active = 0;
  vi.spyOn(cache, "subscribe").mockImplementation(/** Track active listener count across key switches and shared readers. */ (listener) => {
    active += 1;
    const unsub = realSubscribe(listener);
    let cleaned = false;
    return /** Decrement active listener count once. */ () => {
      if (!cleaned) {
        cleaned = true;
        active -= 1;
      }
      unsub();
    };
  });

  const rowsA = [restMember(0, TASK_A, "alpha", "Alpha A")];
  const benchBWalk = deferredPage();
  const confirmA = deferredPage();
  const membersSpy = vi
    .spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers")
    .mockResolvedValueOnce({ items: rowsA, total: 1, limit: 500, offset: 0 })
    .mockImplementationOnce(/** Hold BENCH_B walk open so B has no success before returning to A. */ () => benchBWalk.promise)
    .mockImplementationOnce(/** Hold BENCH_A re-entry confirming walk open. */ () => confirmA.promise);
  let zeroA: ZeroCustomMemberList | undefined;
  zeroMocks.memberList.mockImplementation(/** Route Zero partial state to BENCH_ID while keeping BENCH_B on REST. */ (id) => (id === BENCH_ID ? zeroA : undefined));

  let benchmarkId = BENCH_ID;
  const hook = renderHook(/** Switch A -> B (no B success) -> A and verify identical confirmation baseline. */ () => useCustomBenchmarkMembers("alice", benchmarkId), {
    wrapper: /** Supply QueryClient. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));
  expect(hook.result.current.restFallbackPending).toBe(false);
  expect(active).toBe(1);

  // Switch A -> B with no B success, keep B observed so A re-entry does not cancel B's fetch, then return to A.
  benchmarkId = BENCH_B;
  hook.rerender();
  await flushAsync();
  expect(active).toBe(1);
  const hookB = renderHook(/** Keep BENCH_B observed so switching hook back to A leaves benchBWalk uncanceled. */ () => useCustomBenchmarkMembers("alice", BENCH_B), {
    wrapper: /** Supply QueryClient. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  expect(active).toBe(2);

  benchmarkId = BENCH_ID;
  zeroA = { items: [zeroMember(0, TASK_A, "alpha", "Alpha A")], partial: true };
  hook.rerender();
  expect(hook.result.current.restFallbackPending).toBe(true);
  expect(active).toBe(2);

  zeroA = undefined;
  hook.rerender();
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(3);
  expect(hook.result.current.restFallbackPending).toBe(true);

  // Late B response must reach non-manual cache success while A is pending, yet B, detail, and manual A writes must NOT unlock A.
  benchBWalk.resolve({ items: [restMember(0, TASK_B, "beta", "Late B")], total: 1, limit: 500, offset: 0 });
  await flushAsync(client, benchBKey);
  expect(benchBNonManualSuccesses).toBe(1);
  expect(client.getQueryState(benchBKey)?.dataUpdateCount).toBe(1);
  expect(hookB.result.current.data?.[0]?.task.title).toBe("Late B");
  expect(hook.result.current.restFallbackPending).toBe(true);

  await act(/** Emit unrelated non-manual success and manual setQueryData on A. */ async () => {
    await client.fetchQuery({ queryKey: customBenchmarkKeys.detail("alice", BENCH_ID), queryFn: /** Return synthetic header. */ async () => benchmarkHeader(1) });
    client.setQueryData(customBenchmarkKeys.members("alice", BENCH_ID), rowsA);
  });
  await flushAsync();
  expect(hook.result.current.restFallbackPending).toBe(true);
  hookB.unmount();
  expect(active).toBe(1);
  stopBenchBProbe();

  // Genuine identical confirmation on A unlocks cleanly.
  confirmA.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha A")], total: 1, limit: 500, offset: 0 });
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));
  expect(hook.result.current.restFallbackPending).toBe(false);

  // Evicting via removeQueries while pending must never unlock stale rows, and subsequent confirmation unlocks.
  const postEvictConfirm = deferredPage();
  membersSpy.mockImplementationOnce(/** Hold post-eviction REST walk open. */ () => postEvictConfirm.promise);
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha A")], partial: true });
  hook.rerender();
  expect(hook.result.current.restFallbackPending).toBe(true);
  await act(/** Remove the cached query while partial/pending without assuming observer data clears immediately. */ async () => {
    client.removeQueries({ queryKey: customBenchmarkKeys.members("alice", BENCH_ID), exact: true });
  });
  zeroMocks.memberList.mockReturnValue(undefined);
  hook.rerender();
  await flushAsync();
  // Either rows are hidden (data undefined, isPending true) or still gated (restFallbackPending true); never ready with stale data.
  expect(hook.result.current.data === undefined || hook.result.current.restFallbackPending).toBe(true);
  postEvictConfirm.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha A")], total: 1, limit: 500, offset: 0 });
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));
  expect(hook.result.current.restFallbackPending).toBe(false);
  expect(hook.result.current.data?.[0]?.task.title).toBe("Alpha A");

  hook.unmount();
  expect(active).toBe(0);

  // Shared mounted readers on same (client, key): both unlock on one deduplicated confirm and clean up independently.
  const sharedConfirm = deferredPage();
  membersSpy.mockReset();
  membersSpy.mockImplementationOnce(/** Hold single deduplicated confirm walk for two shared readers. */ () => sharedConfirm.promise);
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha A")], partial: true });
  const r1 = renderHook(/** First shared reader. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
    wrapper: /** Supply shared QueryClient. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  const r2 = renderHook(/** Second shared reader. */ () => useCustomBenchmarkMembers("alice", BENCH_ID), {
    wrapper: /** Supply shared QueryClient. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  expect(active).toBe(2);
  expect(r1.result.current.restFallbackPending).toBe(true);
  expect(r2.result.current.restFallbackPending).toBe(true);

  zeroMocks.memberList.mockReturnValue(undefined);
  r1.rerender();
  r2.rerender();
  await flushAsync();
  expect(membersSpy).toHaveBeenCalledTimes(1);
  expect(r1.result.current.restFallbackPending).toBe(true);
  expect(r2.result.current.restFallbackPending).toBe(true);

  sharedConfirm.resolve({ items: [restMember(0, TASK_A, "alpha", "Alpha A")], total: 1, limit: 500, offset: 0 });
  await flushAsync(client, customBenchmarkKeys.members("alice", BENCH_ID));
  expect(r1.result.current.restFallbackPending).toBe(false);
  expect(r2.result.current.restFallbackPending).toBe(false);
  r1.unmount();
  expect(active).toBe(1);
  r2.unmount();
  expect(active).toBe(0);

  // Keyed remount per ViewerQueryClient pattern isolates clients and cleans up prior client's listener.
  const clientBob = createQueryClient();
  observeQueryCacheRefusals(clientBob);
  const bobCache = clientBob.getQueryCache();
  const realBobSubscribe = bobCache.subscribe.bind(bobCache);
  let activeBob = 0;
  vi.spyOn(bobCache, "subscribe").mockImplementation(/** Track Bob's QueryClient active listeners. */ (listener) => {
    activeBob += 1;
    const unsub = realBobSubscribe(listener);
    let cleaned = false;
    return /** Decrement Bob's listener count once. */ () => {
      if (!cleaned) {
        cleaned = true;
        activeBob -= 1;
      }
      unsub();
    };
  });
  membersSpy.mockReset();
  membersSpy.mockResolvedValueOnce({ items: [restMember(0, TASK_C, "gamma", "Bob Task")], total: 1, limit: 500, offset: 0 });

  /** Probe component keyed by viewer scope like ViewerQueryClient. */
  function ViewerProbe({ viewer }: { viewer: string }) {
    const m = useCustomBenchmarkMembers(viewer, BENCH_ID);
    return <span data-testid="viewer-probe">{`${viewer}|${m.restFallbackPending}|${m.data?.[0]?.task.title ?? "none"}`}</span>;
  }
  zeroMocks.memberList.mockReturnValue({ items: [zeroMember(0, TASK_A, "alpha", "Alpha A")], partial: true });
  const keyed = render(
    <QueryClientProvider key="alice" client={client}>
      <ViewerProbe key="alice" viewer="alice" />
    </QueryClientProvider>,
  );
  expect(active).toBe(1);
  expect(screen.getByTestId("viewer-probe")).toHaveTextContent("alice|true|Alpha A");

  zeroMocks.memberList.mockReturnValue(undefined);
  keyed.rerender(
    <QueryClientProvider key="bob" client={clientBob}>
      <ViewerProbe key="bob" viewer="bob" />
    </QueryClientProvider>,
  );
  await flushAsync(clientBob, customBenchmarkKeys.members("bob", BENCH_ID));
  expect(active).toBe(0);
  expect(activeBob).toBe(1);
  expect(screen.getByTestId("viewer-probe")).toHaveTextContent("bob|false|Bob Task");

  keyed.unmount();
  expect(activeBob).toBe(0);
});
