import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import * as repoClient from "@/data/repo-sources-client";
import type { RepoImport } from "@/data/repo-sources-client";
import { IdentityProvider } from "@/lib/identity";
import { clearPendingWrites, PENDING_WRITE_MS } from "@/lib/pending-writes";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroRepoImport } from "@/lib/zero-reads";

/** Controlled replica answers and live-subject subscriptions for this test. */
const replica = vi.hoisted(() => ({
  imports: undefined as ZeroRepoImport[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined,
  byKey: new Map<string, ZeroRepoImport[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined>(),
  liveCalls: [] as (string | false | null | undefined)[][],
}));

vi.mock("@/lib/zero-reads", () => ({
  REPO_IMPORTS_WINDOW: 20,
  useZeroRepoSources: /** Unused here; stay on REST if called. */ () => undefined,
  useZeroRepoImports: /** Return per-key or default replica import rows. */ (
    sourceId: string,
    manifestPath: string | null,
  ) => {
    const key = `${sourceId}:${manifestPath ?? "*"}`;
    return replica.byKey.has(key) ? replica.byKey.get(key) : replica.imports;
  },
}));

vi.mock("@/lib/live-events", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/live-events")>();
  return {
    ...actual,
    useLiveSubjects: /** Record every live-subject list the hook subscribes to. */ (
      subjects: readonly (string | false | null | undefined)[],
    ) => {
      replica.liveCalls.push([...subjects]);
    },
  };
});

import {
  RepoImportCell,
  markRepoImportWrite,
  repoImportsWriteKey,
  useRepoImports,
} from "./repo-imports";

const IDENTITY = { userId: "alice", displayName: "Alice", role: "contributor" as const, canReview: false };
const SOURCE_ID = "11111111-1111-4111-8111-111111111111";
const IMPORT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1";
const CREATED_AT = 1_700_000_000_000;
const FINISHED_AT = 1_700_000_060_000;

const ZERO_IMPORT: ZeroRepoImport = {
  importId: IMPORT_ID,
  sourceId: SOURCE_ID,
  manifestPath: "se.toml",
  commitSha: "abcdef1234567",
  state: "running",
  reason: null,
  createdAt: CREATED_AT,
  finishedAt: null,
  tasks: [
    { importId: IMPORT_ID, path: "tasks/a", state: "done", taskId: "t1", trusted: true, reason: null, hasReviewSnapshot: true },
    { importId: IMPORT_ID, path: "tasks/b", state: "pending", taskId: null, trusted: false, reason: null, hasReviewSnapshot: false },
  ],
};

const PAGE_IMPORT: RepoImport = {
  import_id: IMPORT_ID,
  source_id: SOURCE_ID,
  manifest_path: "se.toml",
  commit_sha: "abcdef1234567",
  state: "running",
  reason: null,
  created_at: new Date(CREATED_AT).toISOString(),
  finished_at: null,
  tasks: [
    { path: "tasks/a", state: "pending", task_id: null, trusted: false, reason: null },
    { path: "tasks/b", state: "pending", task_id: null, trusted: false, reason: null },
  ],
  human_review_task_count: 0,
};

/** Wrap hook and component renders with a fresh QueryClient and signed-in identity. */
function makeWrapper(client?: QueryClient) {
  const qc = client ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    client: qc,
    /** Provider tree for tests. */
    Wrapper({ children }: { children: ReactNode }) {
      return (
        <QueryClientProvider client={qc}>
          <IdentityProvider initialIdentity={IDENTITY}>{children}</IdentityProvider>
        </QueryClientProvider>
      );
    },
  };
}

beforeEach(/** Reset mocked replica state, live subscriptions and pending writes. */ () => {
  replica.imports = undefined;
  replica.byKey.clear();
  replica.liveCalls = [];
  clearPendingWrites();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("answers useRepoImports from Zero with human_review_task_count, zero REST calls, and no SSE subscription", /** Verify replica mapping and suppression of REST and SSE while Zero answers. */ async () => {
  replica.imports = [ZERO_IMPORT];
  const fetchSpy = vi.spyOn(repoClient, "fetchRepoImports");
  const { Wrapper } = makeWrapper();
  const { result } = renderHook(() => useRepoImports(SOURCE_ID, "se.toml"), { wrapper: Wrapper });
  await waitFor(() => expect(result.current.data).toHaveLength(1));
  expect(result.current.data?.[0]).toEqual({
    import_id: IMPORT_ID,
    source_id: SOURCE_ID,
    manifest_path: "se.toml",
    commit_sha: "abcdef1234567",
    state: "running",
    reason: null,
    created_at: new Date(CREATED_AT).toISOString(),
    finished_at: null,
    tasks: [
      { path: "tasks/a", state: "done", task_id: "t1", trusted: true, reason: null },
      { path: "tasks/b", state: "pending", task_id: null, trusted: false, reason: null },
    ],
    human_review_task_count: 1,
  });
  expect(fetchSpy).not.toHaveBeenCalled();
  expect(replica.liveCalls.every((subjects) => subjects.every((s) => !s))).toBe(true);
});

it("falls back to REST and subscribes to repo_imports SSE when Zero is unavailable or revoked, and waits while pending", /** Verify ZERO_PENDING waits, while undefined and revocation trigger REST + SSE. */ async () => {
  const fetchSpy = vi.spyOn(repoClient, "fetchRepoImports").mockResolvedValue([PAGE_IMPORT]);
  const { Wrapper } = makeWrapper();
  replica.imports = ZERO_PENDING;
  const { result, rerender } = renderHook(() => useRepoImports(SOURCE_ID, "se.toml"), { wrapper: Wrapper });
  expect(result.current.isPending).toBe(true);
  expect(fetchSpy).not.toHaveBeenCalled();

  replica.imports = { zeroReadRevokedAt: Date.now() };
  rerender();
  await waitFor(() => expect(result.current.data).toEqual([PAGE_IMPORT]));
  expect(fetchSpy).toHaveBeenCalledTimes(1);
  expect(replica.liveCalls.at(-1)).toContain("repo_imports:alice");
});

it("updates running import progress live from replica and invalidates tasks/sources on finish with zero REST calls", /** Verify live folder counts and onFinished invalidations without REST reads. */ async () => {
  replica.imports = [ZERO_IMPORT];
  const fetchSpy = vi.spyOn(repoClient, "fetchRepoImports");
  const { client, Wrapper } = makeWrapper();
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  const source: repoClient.RepoSource = {
    source_id: SOURCE_ID,
    installation_id: 7,
    github_repo_id: 9,
    full_name: "acme/evals",
    default_branch: "main",
    manifest_path: "se.toml",
    created_at: new Date(CREATED_AT).toISOString(),
    snapshot: null,
    snapshot_stale_at: null,
    benchmarks: [],
  };
  const { getByText, rerender } = render(
    <Wrapper>
      <RepoImportCell source={source} manifestPath="se.toml" canWrite />
    </Wrapper>,
  );
  expect(getByText(/1 of 2 read/)).toBeTruthy();

  // Replica finishes second task and marks import done.
  replica.imports = [
    {
      ...ZERO_IMPORT,
      state: "done",
      finishedAt: FINISHED_AT,
      tasks: [
        ZERO_IMPORT.tasks[0],
        { ...ZERO_IMPORT.tasks[1], state: "done", taskId: "t2", trusted: true, hasReviewSnapshot: true },
      ],
    },
  ];
  rerender(
    <Wrapper>
      <RepoImportCell source={source} manifestPath="se.toml" canWrite />
    </Wrapper>,
  );
  await waitFor(() => expect(getByText(/2 of 2 read/)).toBeTruthy());
  expect(getByText(/Human review supported: 2 tasks/)).toBeTruthy();
  expect(fetchSpy).not.toHaveBeenCalled();
  expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["tasks", "alice"] });
  expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["repo-sources", "alice"] });
});

it("overlays a started import in useRepoImports until replication, falls back after expiry, and isolates sibling sets", /** Exercise useRepoImports directly for pending-write overlay, clear-on-replica, expired fallback, and sibling isolation. */ async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const fetchSpy = vi.spyOn(repoClient, "fetchRepoImports").mockResolvedValue([PAGE_IMPORT]);
    const { Wrapper } = makeWrapper();
    replica.imports = [];
    markRepoImportWrite("alice", SOURCE_ID, "se.toml", PAGE_IMPORT);

    const { result, rerender } = renderHook(() => useRepoImports(SOURCE_ID, "se.toml"), { wrapper: Wrapper });
    expect(result.current.data).toEqual([PAGE_IMPORT]);
    expect(fetchSpy).not.toHaveBeenCalled();

    // All-sets (*) views also display the started import immediately until replication.
    const allSets = renderHook(() => useRepoImports(SOURCE_ID, null), { wrapper: Wrapper });
    expect(allSets.result.current.data).toEqual([PAGE_IMPORT]);

    // Replica delivers the import already progressed to done: overlay clears and replica state shows.
    const progressed: ZeroRepoImport = { ...ZERO_IMPORT, state: "done", finishedAt: FINISHED_AT };
    replica.imports = [progressed];
    rerender();
    allSets.rerender();
    expect(result.current.data?.[0]?.state).toBe("done");
    expect(result.current.data?.[0]?.finished_at).toBe(new Date(FINISHED_AT).toISOString());
    expect(allSets.result.current.data?.[0]?.state).toBe("done");
    expect(fetchSpy).not.toHaveBeenCalled();

    // If a started import never replicates before PENDING_WRITE_MS, REST + SSE take over for that set alone.
    replica.imports = [];
    const secondImport: RepoImport = { ...PAGE_IMPORT, import_id: "33333333-3333-4333-8333-333333333333" };
    fetchSpy.mockResolvedValue([secondImport]);
    markRepoImportWrite("alice", SOURCE_ID, "se.toml", secondImport);
    rerender();
    expect(result.current.data).toEqual([secondImport]);

    const sibling = renderHook(() => useRepoImports(SOURCE_ID, "evals/se.toml"), { wrapper: Wrapper });
    replica.liveCalls = [];
    await act(/** Advance past pending-write expiry. */ async () => {
      await vi.advanceTimersByTimeAsync(PENDING_WRITE_MS + 50);
    });
    rerender();
    sibling.rerender();
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith(SOURCE_ID, "se.toml", expect.anything()));
    expect(replica.liveCalls.some(/** Expired se.toml subscribes to repo_imports SSE. */ (subjects) => subjects.includes("repo_imports:alice"))).toBe(true);
    expect(fetchSpy).not.toHaveBeenCalledWith(SOURCE_ID, "evals/se.toml", expect.anything());
    expect(sibling.result.current.data).toEqual([]);
  } finally {
    vi.useRealTimers();
  }
});

it("gives the all-sets null key a distinct pending-write key from a manifest path named *", /** Verify null and "*" cannot collide in pending-write keys. */ () => {
  expect(repoImportsWriteKey("alice", SOURCE_ID, null)).not.toBe(
    repoImportsWriteKey("alice", SOURCE_ID, "*"),
  );
});
