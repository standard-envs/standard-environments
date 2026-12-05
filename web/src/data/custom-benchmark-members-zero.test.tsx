import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { CustomBenchmarkDetail } from "@/app/(app)/benchmarks/custom/[id]/custom-benchmark-detail";
import { Refinement } from "@/components/task-qa/refinement";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { useCustomBenchmarkMemberCounts } from "@/data/custom-benchmark-members-hooks";
import { customBenchmarkKeys, useMembersRefreshOnSettle } from "@/data/custom-benchmarks-hooks";
import * as personNamesApi from "@/data/person-names-client";
import * as pluginSettingsApi from "@/data/plugin-settings-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { useRunGroups } from "@/data/run-groups-hooks";
import * as taskQaApi from "@/data/task-qa-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCustomMember, ZeroCustomMemberList, ZeroCustomMemberPage } from "@/lib/zero-reads";

const zeroMocks = vi.hoisted(() => ({
  memberList: vi.fn<(benchmarkId?: string, enabled?: boolean) => ZeroCustomMemberList | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined>(),
  memberPage: vi.fn<(query?: { benchmarkId: string; after?: number; limit: number }, enabled?: boolean) => ZeroCustomMemberPage | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined>(),
  memberDocuments: vi.fn(),
  benchmark: vi.fn(),
  community: vi.fn(),
  personNames: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  usePathname: () => "/benchmarks/custom/11111111-1111-4111-8111-111111111111",
  useSearchParams: () => new URLSearchParams("view=tasks"),
}));

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({
    identity: { userId: "alice", email: "alice@example.test", displayName: "Alice", role: "contributor" as const },
    capabilities: { canWrite: true, canManage: false },
  }),
}));

vi.mock("@/lib/live-events", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/live-events")>();
  return {
    ...actual,
    useLiveSubjects: () => {},
    useLiveEventVersion: () => 0,
  };
});

vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  MAX_SUBSET_TASKS: 500,
  BenchmarkRunLauncher: ({ taskSelection, selectedTaskCount, totalTaskCount }: { taskSelection: unknown; selectedTaskCount: number; totalTaskCount: number }) => (
    <div data-testid="launch">{JSON.stringify({ selection: taskSelection, count: `${selectedTaskCount}/${totalTaskCount}` })}</div>
  ),
}));

vi.mock("@/lib/zero-reads", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...actual,
    useZeroCustomBenchmark: () => zeroMocks.benchmark(),
    useZeroCommunityBenchmarks: () => zeroMocks.community(),
    useZeroCustomMemberList: (...args: unknown[]) => zeroMocks.memberList(...(args as [])),
    useZeroCustomMemberPage: (query?: { benchmarkId: string; after?: number; limit: number }, enabled?: boolean) =>
      zeroMocks.memberPage(query, enabled),
    useZeroCustomMemberDocuments: (...args: unknown[]) => zeroMocks.memberDocuments(...args),
    useZeroPersonNames: () => zeroMocks.personNames(),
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
function renderWithQuery(ui: React.ReactElement, client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return {
    client,
    ...render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>),
  };
}

beforeEach(() => {
  vi.restoreAllMocks();
  zeroMocks.memberList.mockReset();
  zeroMocks.memberPage.mockReset();
  zeroMocks.memberDocuments.mockReset();
  zeroMocks.benchmark.mockReturnValue(undefined);
  zeroMocks.community.mockReturnValue(undefined);
  zeroMocks.personNames.mockReturnValue({ rows: [{ userId: "acme", displayName: "Acme Corp", role: "contributor" }], held: false });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(3));
  vi.spyOn(customBenchmarksApi, "fetchBehindForksSummary").mockResolvedValue(false);
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
});

afterEach(() => {
  cleanup();
});

it("reads custom benchmark members and visible documents from Zero without REST member walks or identity/names calls", async () => {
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

  await waitFor(() => expect(screen.getByText("Alpha Task")).toBeTruthy());
  expect(screen.getByText("Beta Task")).toBeTruthy();
  expect(screen.getByText("Gamma Task")).toBeTruthy();

  // Zero member read makes 0 REST member walks and 0 /identity/names calls.
  expect(membersSpy).not.toHaveBeenCalled();
  expect(personNamesApi.fetchPersonNames).not.toHaveBeenCalled();
  // Batched counts and visible task documents are requested for visible page task IDs only.
  expect(countsSpy).toHaveBeenCalledWith(BENCH_ID, [TASK_A, TASK_B, TASK_C], expect.any(AbortSignal), true);
  expect(zeroMocks.memberDocuments).toHaveBeenCalledWith(BENCH_ID, [TASK_A, TASK_B, TASK_C], true);
  // Grade counts from batched counts render on the rows, and canRun=false omits Fork.
  await waitFor(() => expect(screen.getByText("5")).toBeTruthy());
  expect(screen.getByRole("button", { name: "Fork acme/alpha" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Fork acme/beta" })).toBeNull();

  // Select every task excludes unrunnable members across the whole benchmark.
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    selection: { mode: "subset", taskIds: [TASK_A, TASK_B] },
    count: "2/3",
  });

  // Reordering and saving posts the full ordered task list.
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  fireEvent.click(screen.getByRole("button", { name: "Save order" }));
  await waitFor(() => expect(orderSpy).toHaveBeenCalledWith(BENCH_ID, [TASK_B, TASK_A, TASK_C], [TASK_A, TASK_B, TASK_C]));
});

it("applies off-page unrunnableTaskIds so Select every task excludes blocked members beyond page 1", async () => {
  const members = Array.from({ length: 105 }, (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const offPageBlockedId = members[102].taskId;
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(105));
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map(
      members.slice(0, 100).map((m) => [
        m.taskId,
        { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
      ]),
    ),
    unrunnableTaskIds: [offPageBlockedId],
  });
  zeroMocks.memberList.mockReturnValue({ items: members, total: 105 });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(1));
  // Visible-page batching sends only page 1's 100 task IDs, not all 105.
  expect(countsSpy.mock.calls[0][1]).toHaveLength(100);
  expect(zeroMocks.memberDocuments).toHaveBeenCalledWith(BENCH_ID, members.slice(0, 100).map((m) => m.taskId), true);
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  // 105 total - 1 off-page unrunnable = 104 runnable tasks selected.
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { selection: { mode: string; taskIds?: string[] }; count: string };
  expect(launch.count).toBe("104/105");
  expect(launch.selection.mode).toBe("subset");
  expect(launch.selection.taskIds).toHaveLength(104);
  expect(launch.selection.taskIds).not.toContain(offPageBlockedId);
});

it("fails closed on Zero revocation and falls back to REST without retaining stale Zero members", async () => {
  const restMember: customBenchmarksApi.CustomBenchmarkMember = {
    ordinal: 0,
    runCount: 1,
    gradedTrialCount: 3,
    canRun: true,
    task: {
      id: TASK_A, org: "acme", name: "alpha", title: "Rest Alpha",
      domain: null, category: null, difficulty: null, state: "accepted",
      version: 1, digest: "sha256:alpha", tags: [], appSlugs: [],
      createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private",
      contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null,
    },
  };
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restMember], total: 1, limit: 500, offset: 0,
  });
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts");
  zeroMocks.memberList.mockReturnValue({ zeroReadRevokedAt: Date.now() });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(() => expect(screen.getByText("Rest Alpha")).toBeTruthy());
  expect(membersSpy).toHaveBeenCalledTimes(1);
  // REST fallback already returns viewer facts, so no redundant POST /tasks/counts is sent.
  expect(countsSpy).not.toHaveBeenCalled();
});

it("fails closed on 404 from batched counts without leaving stale Zero members visible", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError("Custom benchmark not found", 404),
  );
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Stale Zero Alpha")],
    total: 1,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(() => expect(screen.getByText(/Custom benchmark not found/i)).toBeTruthy());
  expect(screen.queryByText("Stale Zero Alpha")).toBeNull();
  expect(membersSpy).not.toHaveBeenCalled();
});

it("falls back to REST members when batched counts hits a non-access error", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503),
  );
  const restMember: customBenchmarksApi.CustomBenchmarkMember = {
    ordinal: 0, runCount: 1, gradedTrialCount: 2, canRun: true,
    task: {
      id: TASK_A, org: "acme", name: "alpha", title: "Fallback Alpha",
      domain: null, category: null, difficulty: null, state: "accepted",
      version: 1, digest: "sha256:alpha", tags: [], appSlugs: [],
      createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private",
      contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null,
    },
  };
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restMember], total: 1, limit: 500, offset: 0,
  });
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")],
    total: 1,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(() => expect(screen.getByText("Fallback Alpha")).toBeTruthy());
  expect(membersSpy).toHaveBeenCalledTimes(1);
});

it("invalidates visible memberCounts on run settle without walking REST members", async () => {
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
    .mockResolvedValueOnce({
      items: [settledGroup],
      total: 1,
      limit: 50,
      offset: 0,
    });
  /** Mount the settle watcher and expose the current active-run state so the test waits for commit. */
  function Probe() {
    const source = runGroupsApi.customBenchmarkSource(BENCH_ID);
    useMembersRefreshOnSettle("alice", source, BENCH_ID);
    const groups = useRunGroups("alice", source, { limit: 50, offset: 0 });
    const running = groups.data?.items[0]?.progress.runningCount;
    return <span data-testid="status">{running == null ? "loading" : running > 0 ? "running" : "settled"}</span>;
  }
  renderWithQuery(<Probe />, client);
  await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("running"));
  await client.refetchQueries({ queryKey: ["run-groups"] });
  await waitFor(() => expect(groupsSpy).toHaveBeenCalledTimes(2));
  await waitFor(() =>
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: customBenchmarkKeys.memberCounts("alice", BENCH_ID) }),
  );
  expect(membersSpy).not.toHaveBeenCalled();
});

it("reads Refinement evaluation picker pages from Zero with keyset pagination and zero REST member calls", async () => {
  vi.spyOn(pluginSettingsApi, "fetchPluginSettings").mockResolvedValue([]);
  vi.spyOn(pluginSettingsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([benchmarkHeader(102)]);
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  vi.spyOn(taskQaApi, "qaRequest").mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (path.includes("/refinements?")) {
      return [{
        refinement_id: "rev-11111111",
        objective: "Tighten checks",
        target: { key: "plugin:run-analysis", paths: ["SKILL.md"], request: {} },
        status: "proposed",
        execution_status: "ready",
        error: null,
        active_refinement_id: null,
        candidate: {},
        feedback: [],
        proposal_id: null,
        experiment: null,
        evaluation: {},
      }];
    }
    return [];
  });
  zeroMocks.memberPage.mockImplementation((query) => {
    if (!query) return undefined;
    if (query.after === undefined) {
      return { items: [zeroMember(0, TASK_A, "page1-alpha", "Page 1 Alpha")], total: 102, next: 99 };
    }
    return { items: [zeroMember(100, TASK_B, "page2-beta", "Page 2 Beta")], total: 102, next: null };
  });

  renderWithQuery(
    <Refinement
      row={{
        session_id: "session-1",
        context_revision: 1,
        turns: [],
      } as never}
      benchmarkId={BENCH_ID}
      onObjectiveChange={() => {}}
    />,
  );

  fireEvent.click(screen.getByText("Refine a skill"));
  await waitFor(() => expect(screen.getByText("page1-alpha")).toBeTruthy());
  expect(membersSpy).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Next tasks" }));
  await waitFor(() => expect(screen.getByText("page2-beta")).toBeTruthy());
  expect(zeroMocks.memberPage).toHaveBeenCalledWith({ benchmarkId: BENCH_ID, after: 99, limit: 100 }, true);
  expect(membersSpy).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Next tasks" })).toBeDisabled();

  fireEvent.click(screen.getByRole("button", { name: "Previous tasks" }));
  await waitFor(() => expect(screen.getByText("page1-alpha")).toBeTruthy());
  expect(membersSpy).not.toHaveBeenCalled();
});

it("disables individual row and bulk selection while initial Zero counts are pending", async () => {
  let resolveCounts!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockImplementation(
    () => new Promise((resolve) => { resolveCounts = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);

  await waitFor(() => expect(screen.getByText("Alpha Task")).toBeTruthy());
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

  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled();
});

it("refreshes counts when an off-page member is appended and keeps uncounted blocked members out of select-all", async () => {
  const pageOneMembers = Array.from({ length: 100 }, (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const appendedBlocked = zeroMember(100, "00000000-0000-4000-8000-000000000999", "task-blocked", "Blocked Offpage");
  const pageItems = new Map(
    pageOneMembers.map((m) => [
      m.taskId,
      { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
    ]),
  );
  let resolveSecond!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({ items: pageItems, unrunnableTaskIds: [] })
    .mockImplementationOnce(() => new Promise((resolve) => { resolveSecond = resolve; }));
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(100));
  zeroMocks.memberList.mockReturnValue({ items: pageOneMembers, total: 100 });

  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  expect(countsSpy).toHaveBeenCalledTimes(1);

  // Another tab appends an off-page blocked member: Zero list updates while page-1 IDs stay identical.
  zeroMocks.memberList.mockReturnValue({ items: [...pageOneMembers, appendedBlocked], total: 101 });
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );

  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(2));
  // Header select-all stays disabled while the refreshed counts are in flight.
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();

  resolveSecond({ items: pageItems, unrunnableTaskIds: [appendedBlocked.taskId] });
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { selection: { mode: string; taskIds?: string[] }; count: string };
  expect(launch.count).toBe("100/101");
  expect(launch.selection.mode).toBe("subset");
  expect(launch.selection.taskIds).not.toContain(appendedBlocked.taskId);
});

it("retains Zero-backed MemberTable and unsaved order when switching from Tasks to Runs and back", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  zeroMocks.memberList.mockImplementation((_id?: string, enabled?: boolean) =>
    enabled === false
      ? undefined
      : { items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")], total: 2 },
  );

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(() => expect(screen.getByText("Alpha Task")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  fireEvent.click(screen.getByRole("tab", { name: /^Runs/i }));
  fireEvent.click(screen.getByRole("tab", { name: /^Tasks/i }));
  // Unsaved order bar is still present because MemberTable never unmounted while Tasks was hidden.
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
});

it("sends include_unrunnable=false on page flips and preserves unsaved order during non-access REST fallback", async () => {
  const members = Array.from({ length: 105 }, (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const offPageBlockedId = members[102].taskId;
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(105));
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(0, 100).map((m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: [offPageBlockedId],
    })
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(100).map((m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: m.taskId !== offPageBlockedId, admission: m.taskId !== offPageBlockedId ? "accepted" : "no_bundle", reason: m.taskId !== offPageBlockedId ? null : "no bundle" }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: null,
    });
  zeroMocks.memberList.mockReturnValue({ items: members, total: 105 });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(1));
  expect(countsSpy.mock.calls[0][3]).toBe(true);

  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(2));
  // Page 2 skips the full-benchmark unrunnable scan while keeping cached unrunnableTaskIds.
  expect(countsSpy.mock.calls[1][3]).toBe(false);
  expect(countsSpy.mock.calls[1][1]).toHaveLength(5);
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { count: string };
  expect(launch.count).toBe("104/105");
});

it("keeps MemberTable mounted with unsaved order during non-access counts fallback until REST settles", async () => {
  let rejectSecond!: (error: Error) => void;
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map([
        [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
        [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      ]),
      unrunnableTaskIds: [],
    })
    .mockImplementationOnce(() => new Promise((_, reject) => { rejectSecond = reject; }));
  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(1));
  // Reordering changes visibleTaskIds order and triggers a second counts call.
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(2));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  rejectSecond(new customBenchmarksApi.CustomBenchmarkRequestError("temporarily unavailable", 503));
  await waitFor(() => expect(membersSpy).toHaveBeenCalledTimes(1));
  // While REST is still in flight, MemberTable stays mounted (preserving unsaved order)
  // and keeps selection gated until REST supplies authoritative runReadiness!
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();

  resolveRest({
    items: [
      {
        ordinal: 0, runCount: 0, gradedTrialCount: 0, canRun: true,
        task: { id: TASK_A, org: "acme", name: "alpha", title: "Alpha Task", domain: null, category: null, difficulty: null, state: "accepted", version: 1, digest: "sha256:alpha", tags: [], appSlugs: [], createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private", contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null, runReadiness: { runnable: true, admission: "accepted", reason: null } },
      },
      {
        ordinal: 1, runCount: 0, gradedTrialCount: 0, canRun: true,
        task: { id: TASK_B, org: "acme", name: "beta", title: "Beta Task", domain: null, category: null, difficulty: null, state: "accepted", version: 1, digest: "sha256:beta", tags: [], appSlugs: [], createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private", contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null, runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" } },
      },
    ],
    total: 2, limit: 500, offset: 0,
  });
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
});

it("preserves unsaved order and gates selection during a Zero disconnect fallback until REST settles", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  let resolveRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  const { rerender, client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("button", { name: "Move beta up" }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();

  // Zero disconnects -> hook returns undefined -> REST starts without unmounting MemberTable.
  zeroMocks.memberList.mockReturnValue(undefined);
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();

  resolveRest({
    items: [
      {
        ordinal: 0, runCount: 0, gradedTrialCount: 0, canRun: true,
        task: { id: TASK_A, org: "acme", name: "alpha", title: "Alpha Task", domain: null, category: null, difficulty: null, state: "accepted", version: 1, digest: "sha256:alpha", tags: [], appSlugs: [], createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private", contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null, runReadiness: { runnable: true, admission: "accepted", reason: null } },
      },
      {
        ordinal: 1, runCount: 0, gradedTrialCount: 0, canRun: true,
        task: { id: TASK_B, org: "acme", name: "beta", title: "Beta Task", domain: null, category: null, difficulty: null, state: "accepted", version: 1, digest: "sha256:beta", tags: [], appSlugs: [], createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private", contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null, runReadiness: { runnable: true, admission: "accepted", reason: null } },
      },
    ],
    total: 2, limit: 500, offset: 0,
  });
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("button", { name: "Save order" })).toBeTruthy();
});

it("refreshes benchmark-wide unrunnableTaskIds and gates selection while memberCounts refetch is in flight", async () => {
  let resolveRefetch!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map([
        [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
        [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" }, sourceBenchmark: null, forkOrigin: null }],
      ]),
      unrunnableTaskIds: [TASK_B],
    })
    .mockImplementationOnce(() => new Promise((resolve) => { resolveRefetch = resolve; }));
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Alpha Task"), zeroMember(1, TASK_B, "beta", "Beta Task")],
    total: 2,
  });

  const { client } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />);
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).toBeDisabled();

  // Invalidate memberCounts prefix: selection stays disabled while the refetch is in flight.
  void client.invalidateQueries({ queryKey: customBenchmarkKeys.memberCounts("alice", BENCH_ID) });
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(2));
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
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Beta Task" })).not.toBeDisabled());
  expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled();
});

it("omits stale visible Zero rows absent from a partial 200 counts response and excludes them from selection", async () => {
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
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
  expect(screen.queryByText("Beta Task")).toBeNull();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    selection: { mode: "subset", taskIds: [TASK_A] },
    count: "1/2",
  });
});

it("keeps newer unrunnableTaskIds when overlapping counts responses finish out of order", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  let resolveOlder!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  let resolveNewer!: (value: customBenchmarksApi.CustomBenchmarkTaskCounts) => void;
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockImplementationOnce(() => new Promise((resolve) => { resolveOlder = resolve; }))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveNewer = resolve; }));

  /** Render one counts consumer so we can overlap two page fetches on the same benchmark. */
  function Probe({ id, taskIds }: { id: string; taskIds: readonly string[] }) {
    const query = useCustomBenchmarkMemberCounts("alice", BENCH_ID, taskIds, true, "m1");
    return <span data-testid={id}>{JSON.stringify(query.data?.unrunnableTaskIds ?? null)}</span>;
  }

  const { rerender } = renderWithQuery(<Probe id="older" taskIds={[TASK_A]} />, client);
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(1));

  // Mount a second page consumer before the first resolves so both requests overlap without abort.
  rerender(
    <QueryClientProvider client={client}>
      <Probe id="older" taskIds={[TASK_A]} />
      <Probe id="newer" taskIds={[TASK_B]} />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(2));

  // Newer response resolves first, then older response resolves second and must not clobber cache.
  resolveNewer({
    items: new Map([
      [TASK_B, { taskId: TASK_B, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [TASK_C],
  });
  await waitFor(() => expect(screen.getByTestId("newer")).toHaveTextContent(JSON.stringify([TASK_C])));

  resolveOlder({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [TASK_A, TASK_B],
  });
  await waitFor(() =>
    expect(
      client.getQueryData(customBenchmarkKeys.memberCountsForPage("alice", BENCH_ID, [TASK_A], "m1")),
    ).toBeDefined(),
  );
  expect(client.getQueryData(customBenchmarkKeys.memberUnrunnable("alice", BENCH_ID, "m1"))).toEqual([TASK_C]);
  expect(screen.getByTestId("older")).toHaveTextContent(JSON.stringify([TASK_C]));
  expect(screen.getByTestId("newer")).toHaveTextContent(JSON.stringify([TASK_C]));
});

it("reflects updated shared unrunnableTaskIds when returning to a cached page within staleTime", async () => {
  const members = Array.from({ length: 105 }, (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const offPageTaskId = members[102].taskId;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(105));
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(0, 100).map((m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: [offPageTaskId],
    })
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(100).map((m) => [
          m.taskId,
          // Task 102 is now runnable when page 2 is fetched.
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: null,
    });
  zeroMocks.memberList.mockReturnValue({ items: members, total: 105 });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(1));

  // Flip to page 2 -> reconciles offPageTaskId out of shared unrunnable cache.
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(2));

  // Return to cached page 1 within staleTime -> no 3rd counts call, yet Select every task includes all 105!
  fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  expect(countsSpy).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as { selection: { mode: string }; count: string };
  expect(launch.count).toBe("105/105");
  expect(launch.selection.mode).toBe("all");
});

it("refetches REST and gates selection during disconnect fallback even with fresh cached REST rows", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const staleRestMember: customBenchmarksApi.CustomBenchmarkMember = {
    ordinal: 0, runCount: 0, gradedTrialCount: 0, canRun: true,
    task: {
      id: TASK_A, org: "acme", name: "alpha", title: "Stale Cached Alpha",
      domain: null, category: null, difficulty: null, state: "accepted",
      version: 1, digest: "sha256:alpha", tags: [], appSlugs: [],
      createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private",
      contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null,
      runReadiness: { runnable: true, admission: "accepted", reason: null },
    },
  };
  // Seed a fresh REST entry from an earlier fallback within staleTime.
  client.setQueryData(customBenchmarkKeys.members("alice", BENCH_ID), [staleRestMember]);

  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts").mockResolvedValue({
    items: new Map([
      [TASK_A, { taskId: TASK_A, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null }],
    ]),
    unrunnableTaskIds: [],
  });
  let resolveFreshRest!: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(
    () => new Promise((resolve) => { resolveFreshRest = resolve; }),
  );
  zeroMocks.memberList.mockReturnValue({
    items: [zeroMember(0, TASK_A, "alpha", "Zero Alpha")],
    total: 1,
  });

  const { rerender } = renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).not.toBeDisabled());
  expect(membersSpy).not.toHaveBeenCalled();

  // Zero disconnects: fresh pre-Zero REST cache must not bypass restFallbackPending or skip refetch.
  zeroMocks.memberList.mockReturnValue(undefined);
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByText("Zero Alpha")).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).toBeDisabled();

  // Fresh REST settles with TASK_A now unrunnable.
  resolveFreshRest({
    items: [
      {
        ...staleRestMember,
        task: {
          ...staleRestMember.task,
          title: "Fresh Rest Alpha",
          runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" },
        },
      },
    ],
    total: 1, limit: 500, offset: 0,
  });
  await waitFor(() => expect(screen.getByText("Fresh Rest Alpha")).toBeTruthy());
  expect(screen.getByRole("checkbox", { name: "Select Fresh Rest Alpha" })).toBeDisabled();
});

it("resets Refinement evaluation picker to REST page 1 when Zero revokes mid-pagination", async () => {
  vi.spyOn(pluginSettingsApi, "fetchPluginSettings").mockResolvedValue([]);
  vi.spyOn(pluginSettingsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([benchmarkHeader(102)]);
  vi.spyOn(taskQaApi, "qaRequest").mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (path.includes("/refinements?")) {
      return [{
        refinement_id: "rev-11111111",
        objective: "Tighten checks",
        target: { key: "plugin:run-analysis", paths: ["SKILL.md"], request: {} },
        status: "proposed",
        execution_status: "ready",
        error: null,
        active_refinement_id: null,
        candidate: {},
        feedback: [],
        proposal_id: null,
        experiment: null,
        evaluation: {},
      }];
    }
    return [];
  });
  const restPageOne: customBenchmarksApi.CustomBenchmarkMember = {
    ordinal: 0, runCount: 0, gradedTrialCount: 0, canRun: true,
    task: {
      id: TASK_A, org: "acme", name: "rest-page1-alpha", title: "REST Page 1 Alpha",
      domain: null, category: null, difficulty: null, state: "accepted",
      version: 1, digest: "sha256:alpha", tags: [], appSlugs: [],
      createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private",
      contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null,
    },
  };
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: [restPageOne], total: 1, limit: 100, offset: 0,
  });
  zeroMocks.memberPage.mockImplementation((query) => {
    if (!query) return undefined;
    if (query.after === undefined) {
      return { items: [zeroMember(0, TASK_A, "page1-alpha", "Page 1 Alpha")], total: 102, next: 99 };
    }
    return { items: [zeroMember(100, TASK_B, "page2-beta", "Page 2 Beta")], total: 102, next: null };
  });

  /** Build a fresh Refinement element so rerender re-executes hooks after mock changes. */
  const renderRefinement = () => (
    <Refinement
      row={{ session_id: "session-1", context_revision: 1, turns: [] } as never}
      benchmarkId={BENCH_ID}
      onObjectiveChange={() => {}}
    />
  );
  const { rerender, client } = renderWithQuery(renderRefinement());
  fireEvent.click(screen.getByText("Refine a skill"));
  await waitFor(() => expect(screen.getByText("page1-alpha")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Next tasks" }));
  await waitFor(() => expect(screen.getByText("page2-beta")).toBeTruthy());

  // Zero revokes while on page 2: fallback resets to REST offset 0 without requesting offset 100.
  zeroMocks.memberPage.mockReturnValue({ zeroReadRevokedAt: Date.now() });
  rerender(<QueryClientProvider client={client}>{renderRefinement()}</QueryClientProvider>);

  await waitFor(() => expect(screen.getByText("rest-page1-alpha")).toBeTruthy());
  expect(membersSpy).toHaveBeenCalledTimes(1);
  expect(membersSpy).toHaveBeenCalledWith(BENCH_ID, { offset: 0, limit: 100 }, expect.any(AbortSignal));
  expect(screen.getByRole("button", { name: "Previous tasks" })).toBeDisabled();
});

it("retains omitted stale Zero member exclusions in shared cache across page flips", async () => {
  const members = Array.from({ length: 105 }, (_, i) =>
    zeroMember(i, `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `task-${i}`, `Task ${i}`),
  );
  const missingOnPageOne = members[0].taskId;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(benchmarkHeader(105));
  const countsSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkTaskCounts")
    .mockResolvedValueOnce({
      // Page 1 response omits members[0] (stale Zero row removed/revoked on server).
      items: new Map(
        members.slice(1, 100).map((m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: [],
    })
    .mockResolvedValueOnce({
      items: new Map(
        members.slice(100).map((m) => [
          m.taskId,
          { taskId: m.taskId, runCount: 0, gradedTrialCount: 0, canRun: true, runReadiness: { runnable: true, admission: "accepted", reason: null }, sourceBenchmark: null, forkOrigin: null },
        ]),
      ),
      unrunnableTaskIds: null,
    });
  zeroMocks.memberList.mockReturnValue({ items: members, total: 105 });

  renderWithQuery(<CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />, client);
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(1));

  // Navigate to page 2 before Zero catches up: missingOnPageOne must stay excluded from Select every task.
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select every task" })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  const launch = JSON.parse(screen.getByTestId("launch").textContent ?? "{}") as {
    selection: { mode: string; taskIds?: string[] };
    count: string;
  };
  expect(launch.count).toBe("104/105");
  expect(launch.selection.mode).toBe("subset");
  expect(launch.selection.taskIds).not.toContain(missingOnPageOne);
});

it("keeps Zero rows and readiness gating on a failed fallback fetch even when stale REST rows are cached", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const staleRestMember: customBenchmarksApi.CustomBenchmarkMember = {
    ordinal: 0, runCount: 0, gradedTrialCount: 0, canRun: true,
    task: {
      id: TASK_A, org: "acme", name: "alpha", title: "Stale Cached Alpha",
      domain: null, category: null, difficulty: null, state: "accepted",
      version: 1, digest: "sha256:alpha", tags: [], appSlugs: [],
      createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private",
      contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null,
      runReadiness: { runnable: true, admission: "accepted", reason: null },
    },
  };
  client.setQueryData(customBenchmarkKeys.members("alice", BENCH_ID), [staleRestMember]);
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
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).not.toBeDisabled());

  // Zero disconnects and REST fails with 503: keep Zero row mounted, show error, and keep selection disabled.
  zeroMocks.memberList.mockReturnValue(undefined);
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(screen.getByText(/temporarily unavailable/i)).toBeTruthy());
  expect(screen.getByText("Zero Alpha")).toBeTruthy();
  expect(screen.queryByText("Stale Cached Alpha")).toBeNull();
  expect(screen.getByRole("checkbox", { name: "Select Zero Alpha" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeDisabled();
});

it("refreshes counts when a member review state changes in place in Zero", async () => {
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
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(1));
  expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).toBeDisabled();

  // Review state updates in place with same id and digest -> counts refetch unlocks selection.
  zeroMocks.memberList.mockReturnValue({ items: [acceptedRow], total: 1 });
  rerender(
    <QueryClientProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCH_ID} initialView="tasks" />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(countsSpy).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select Alpha Task" })).not.toBeDisabled());
});
