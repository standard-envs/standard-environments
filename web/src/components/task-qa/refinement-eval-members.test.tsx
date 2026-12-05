import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { Refinement } from "@/components/task-qa/refinement";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import * as pluginSettingsApi from "@/data/plugin-settings-client";
import * as taskQaApi from "@/data/task-qa-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCustomMember, ZeroCustomMemberPage } from "@/lib/zero-reads";

const zeroMocks = vi.hoisted(/** Create hoisted Zero member page mock. */ () => ({
  memberPage: vi.fn<
    (
      query?: { benchmarkId: string; after?: number; limit: number },
      enabled?: boolean,
    ) => ZeroCustomMemberPage | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined
  >(),
}));

vi.mock("@/lib/identity", /** Mock contributor identity for Refinement picker tests. */ () => ({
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

vi.mock("@/lib/zero-reads", /** Mock Zero custom member page reads for Refinement tests. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...actual,
    useZeroCustomMemberPage: /** Forward page arguments to the hoisted mock. */ (
      query?: { benchmarkId: string; after?: number; limit: number },
      enabled?: boolean,
    ) => zeroMocks.memberPage(query, enabled),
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
    createdAt: Date.parse("2026-12-01T00:00:00Z"),
  };
}

/** Build one custom benchmark header for the Refinement benchmark selector. */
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

/** Stub Refinement proposal and plugin endpoints so only member reads vary per test. */
function mockRefinementChrome(taskCount: number) {
  vi.spyOn(pluginSettingsApi, "fetchPluginSettings").mockResolvedValue([]);
  vi.spyOn(pluginSettingsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([benchmarkHeader(taskCount)]);
  vi.spyOn(taskQaApi, "qaRequest").mockImplementation(
    /** Answer refinement target and history reads without hitting network. */ async (path) => {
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
    },
  );
}

/** Build a fresh Refinement element so rerenders re-run hooks after mock changes. */
function refinementTree() {
  return (
    <Refinement
      row={{ session_id: "session-1", context_revision: 1, turns: [] } as never}
      benchmarkId={BENCH_ID}
      onObjectiveChange={/** No-op objective handler. */ () => {}}
    />
  );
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

beforeEach(/** Reset mocks before each Refinement picker test. */ () => {
  vi.restoreAllMocks();
  zeroMocks.memberPage.mockReset();
});

afterEach(/** Unmount rendered trees after each test. */ () => {
  cleanup();
});

it("reads Refinement evaluation picker pages from Zero with keyset pagination and zero REST member calls", /** Paging forward and back uses Zero ordinal cursors without calling REST. */ async () => {
  mockRefinementChrome(102);
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers");
  zeroMocks.memberPage.mockImplementation(/** Serve page 1 and page 2 from Zero keyset cursors. */ (query) => {
    if (!query) return undefined;
    if (query.after === undefined) {
      return { items: [zeroMember(0, TASK_A, "page1-alpha", "Page 1 Alpha")], total: 102, next: 99 };
    }
    return { items: [zeroMember(100, TASK_B, "page2-beta", "Page 2 Beta")], total: 102, next: null };
  });

  renderWithQuery(refinementTree());
  fireEvent.click(screen.getByText("Refine a skill"));
  await waitFor(/** Wait for page 1 task row. */ () => expect(screen.getByText("page1-alpha")).toBeTruthy());
  expect(membersSpy).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Next tasks" }));
  await waitFor(/** Wait for page 2 task row. */ () => expect(screen.getByText("page2-beta")).toBeTruthy());
  expect(zeroMocks.memberPage).toHaveBeenCalledWith({ benchmarkId: BENCH_ID, after: 99, limit: 100 }, true);
  expect(membersSpy).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Next tasks" })).toBeDisabled();

  fireEvent.click(screen.getByRole("button", { name: "Previous tasks" }));
  await waitFor(/** Wait for page 1 task row to return. */ () => expect(screen.getByText("page1-alpha")).toBeTruthy());
  expect(membersSpy).not.toHaveBeenCalled();
});

it("resets Refinement evaluation picker to REST page 1 when Zero revokes mid-pagination", /** Mid-pagination revocation clears Zero cursors and starts REST at offset 0. */ async () => {
  mockRefinementChrome(102);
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
  zeroMocks.memberPage.mockImplementation(/** Serve Zero pages until revocation. */ (query) => {
    if (!query) return undefined;
    if (query.after === undefined) {
      return { items: [zeroMember(0, TASK_A, "page1-alpha", "Page 1 Alpha")], total: 102, next: 99 };
    }
    return { items: [zeroMember(100, TASK_B, "page2-beta", "Page 2 Beta")], total: 102, next: null };
  });

  const { rerender, client } = renderWithQuery(refinementTree());
  fireEvent.click(screen.getByText("Refine a skill"));
  await waitFor(/** Wait for page 1 from Zero. */ () => expect(screen.getByText("page1-alpha")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Next tasks" }));
  await waitFor(/** Wait for page 2 from Zero. */ () => expect(screen.getByText("page2-beta")).toBeTruthy());

  zeroMocks.memberPage.mockReturnValue({ zeroReadRevokedAt: Date.now() });
  rerender(<QueryClientProvider client={client}>{refinementTree()}</QueryClientProvider>);

  await waitFor(/** Wait for REST page 1 fallback. */ () => expect(screen.getByText("rest-page1-alpha")).toBeTruthy());
  expect(membersSpy).toHaveBeenCalledTimes(1);
  expect(membersSpy).toHaveBeenCalledWith(BENCH_ID, { offset: 0, limit: 100 }, expect.any(AbortSignal));
  expect(screen.getByRole("button", { name: "Previous tasks" })).toBeDisabled();
});

it("masks cached REST picker rows on Zero revocation until a fresh REST read succeeds", /** Cached REST rows stay hidden while post-revocation REST is pending or returns 403. */ async () => {
  mockRefinementChrome(1);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const staleTask: customBenchmarksApi.CustomBenchmarkMember = {
    ordinal: 0, runCount: 0, gradedTrialCount: 0, canRun: true,
    task: {
      id: TASK_A, org: "acme", name: "stale-cached-task", title: "Stale Cached Task",
      domain: null, category: null, difficulty: null, state: "accepted",
      version: 1, digest: "sha256:alpha", tags: [], appSlugs: [],
      createdAt: "2026-12-01T00:00:00Z", provenance: "contributed", visibility: "private",
      contributorId: "alice", isFork: false, sourceBenchmark: null, forkOrigin: null,
    },
  };
  client.setQueryData(
    ["refinement-eval-tasks", "/sessions/session-1", BENCH_ID, 0],
    { items: [staleTask], total: 1, limit: 100, offset: 0 },
  );
  let rejectRest!: (error: Error) => void;
  const membersSpy = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementationOnce(
    /** Hold post-revocation REST read open so we verify cached rows stay masked. */
    () => new Promise((_, reject) => { rejectRest = reject; }),
  );
  zeroMocks.memberPage.mockReturnValue({ zeroReadRevokedAt: Date.now() });

  renderWithQuery(refinementTree(), client);
  fireEvent.click(screen.getByText("Refine a skill"));

  await waitFor(/** Confirm fresh REST fetch started despite fresh cache. */ () => expect(membersSpy).toHaveBeenCalledTimes(1));
  expect(screen.queryByText("stale-cached-task")).toBeNull();

  rejectRest(new customBenchmarksApi.CustomBenchmarkRequestError("Forbidden", 403));
  await waitFor(/** Confirm error surfaces while stale cached rows remain hidden. */ () => expect(screen.getByText(/Forbidden/i)).toBeTruthy());
  expect(screen.queryByText("stale-cached-task")).toBeNull();
});
