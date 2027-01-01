import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import type { RepoSource } from "@/data/repo-sources-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroRepoSource } from "@/lib/zero-reads";

/** The replica's repository rows for this test. */
const replica = vi.hoisted(() => ({ sources: undefined as ZeroRepoSource[] | typeof ZERO_PENDING | undefined }));

vi.mock("@/lib/zero-reads", () => ({
  REPO_IMPORTS_WINDOW: 20,
  useZeroRepoSources: /** The rows this test holds. */ () => replica.sources,
  useZeroRepoImports: /** Unused here; leave imports on REST. */ () => undefined,
}));

import { IdentityProvider } from "@/lib/identity";
import { act } from "@testing-library/react";
import { addPendingWrite, clearPendingWrites, PENDING_WRITE_MS, usePendingWrites, useWriteExpired } from "@/lib/pending-writes";

import { markRepoWrite, repoSourceMatches, repoSourcesWriteKey, useRepoSources } from "./repo-imports";

const IDENTITY = { userId: "alice", displayName: "Alice", role: "contributor" as const, canReview: false };
const SOURCE: ZeroRepoSource = { sourceId: "11111111-1111-4111-8111-111111111111", ownerId: "alice", installationId: 7,
  githubRepoId: 9, fullName: "acme/evals", defaultBranch: "main", manifestPath: "se.toml", createdAt: 1_700_000_000_000,
  benchmarks: [{ benchmarkId: "22222222-2222-4222-8222-222222222222", sourceId: "11111111-1111-4111-8111-111111111111",
    manifestPath: "se.toml", importId: null }] };
/** The same repository in the page's shape. */
const PAGE_SOURCE: RepoSource = {
  source_id: SOURCE.sourceId,
  installation_id: SOURCE.installationId,
  github_repo_id: SOURCE.githubRepoId,
  full_name: SOURCE.fullName,
  default_branch: SOURCE.defaultBranch,
  manifest_path: SOURCE.manifestPath,
  created_at: new Date(SOURCE.createdAt).toISOString(),
  snapshot: null,
  snapshot_stale_at: null,
  benchmarks: [],
};

/** A query client and a signed-in identity around each hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <IdentityProvider initialIdentity={IDENTITY}>{children}</IdentityProvider>
    </QueryClientProvider>
  );
}

it("ends an expired add when the source's fields changed after expiry", /** A stale same-id row is not the commit; a changed one is. */ () => {
  vi.useFakeTimers();
  markRepoWrite("alice", PAGE_SOURCE, "add");
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  const stale = [{ ...SOURCE, installationId: 8 }];
  const changed = [{ ...SOURCE, fullName: "acme/renamed" }];
  const { result, rerender } = renderHook(/** Render the expiry flag for a replica snapshot. */ ({ rows }) => useWriteExpired(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: stale as ZeroRepoSource[] },
  });
  expect(result.current).toBe(true);
  rerender({ rows: changed });
  expect(result.current).toBe(false);
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  const removal = renderHook(/** Render the removal override after the confirmed add. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [] as ZeroRepoSource[] },
  });
  expect(removal.result.current).toHaveLength(0);
  vi.useRealTimers();
});

beforeEach(/** Start each test with no replica rows, pending writes or repository marks. */ () => {
  replica.sources = undefined;
  clearPendingWrites();
  vi.unstubAllGlobals();
});

it("answers the repository list from the replica with its eval-set links and no REST read", /** The replica rows are the list. */ async () => {
  replica.sources = [SOURCE];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useRepoSources(), { wrapper });
  await waitFor(() => expect(result.current.data).toHaveLength(1));
  expect(result.current.data?.[0]).toMatchObject({
    full_name: "acme/evals",
    benchmarks: [{ benchmark_id: "22222222-2222-4222-8222-222222222222", manifest_path: "se.toml", current_import_id: null }],
  });
  expect(fetchMock).not.toHaveBeenCalled();
});

it("maps a published snapshot and its stale marker from the replica", /** The page reads both fields from the owner row. */ async () => {
  const snapshot = {
    status: "found" as const,
    commit: "4b3c2d1e0f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
    reason: null,
    sets: [{ path: "se.toml", status: "found" as const, reason: null }],
  };
  replica.sources = [{ ...SOURCE, snapshot, snapshotStaleAt: 1_700_000_000_000 }];
  const { result } = renderHook(() => useRepoSources(), { wrapper });
  await waitFor(() => expect(result.current.data).toHaveLength(1));
  expect(result.current.data?.[0].snapshot).toEqual(snapshot);
  expect(result.current.data?.[0].snapshot_stale_at).toBe(new Date(1_700_000_000_000).toISOString());
});

it("reads the list over REST when the replica holds no rows", /** No replica rows fall back to REST. */ async () => {
  const fetchMock = vi.fn(async (url: string) => {
    expect(url).toContain("/repo-sources");
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useRepoSources(), { wrapper });
  await waitFor(() => expect(result.current.data).toEqual([]));
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("waits on a cached refresh until live Zero takes over", { timeout: 1000 }, /** Keep REST pending through takeover. */ async () => {
  const refresh = Promise.withResolvers<Response>();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json([PAGE_SOURCE])).mockReturnValue(refresh.promise));
  const { result, rerender } = renderHook(() => useRepoSources(), { wrapper });
  await waitFor(() => expect(result.current.data).toEqual([PAGE_SOURCE]));
  void result.current.refetch();
  await waitFor(() => expect(result.current.isFetching).toBe(true));
  expect(result.current.lookupState).toBe("waiting");
  replica.sources = [{ ...SOURCE, fullName: "acme/renamed" }];
  rerender();
  expect(result.current.isFetching).toBe(true);
  expect(result.current.lookupState).toBe("ready");
  expect(result.current.data?.[0].full_name).toBe("acme/renamed");
  refresh.resolve(Response.json([]));
  await waitFor(() => expect(result.current.isFetching).toBe(false));
  expect(result.current.data?.[0].full_name).toBe("acme/renamed");
});

it("distinguishes a failed cached lookup from its retry and an empty answer", { timeout: 1000 }, /** Keep the previous error through retry. */ async () => {
  const retry = Promise.withResolvers<Response>();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json([PAGE_SOURCE]))
    .mockResolvedValueOnce(Response.json({}, { status: 503 })).mockReturnValue(retry.promise));
  const { result, rerender } = renderHook(() => useRepoSources(), { wrapper });
  await waitFor(() => expect(result.current.data).toEqual([PAGE_SOURCE]));
  await result.current.refetch();
  await waitFor(() => expect(result.current.isError).toBe(true));
  expect(result.current.data).toEqual([PAGE_SOURCE]);
  expect(result.current.lookupState).toBe("failed");
  void result.current.refetch();
  await waitFor(() => expect(result.current.isFetching).toBe(true));
  expect(result.current.lookupState).toBe("waiting");
  retry.resolve(Response.json([]));
  await waitFor(() => expect(result.current.data).toEqual([]));
  expect(result.current.lookupState).toBe("ready");
  replica.sources = ZERO_PENDING;
  rerender();
  expect(result.current.lookupState).toBe("waiting");
});

it("requires REST after an unconfirmed removal expires", { timeout: 1000 }, /** The old Zero list stays visible during recovery. */ async () => {
  replica.sources = [SOURCE];
  vi.useFakeTimers();
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  vi.advanceTimersByTime(PENDING_WRITE_MS);
  vi.useRealTimers();
  const read = Promise.withResolvers<Response>();
  vi.stubGlobal("fetch", vi.fn().mockReturnValue(read.promise));
  const { result } = renderHook(() => useRepoSources(), { wrapper });
  expect(result.current.data?.[0].source_id).toBe(SOURCE.sourceId);
  expect(result.current.lookupState).toBe("waiting");
  read.resolve(Response.json([]));
  await waitFor(() => expect(result.current.data).toEqual([]));
  expect(result.current.lookupState).toBe("ready");
});

it("keeps a repository write until the replica carries its fields", /** A stale row is not the write. */ () => {
  const updated = { ...PAGE_SOURCE, installation_id: 8, full_name: "acme/renamed" };
  const stale = [{ ...SOURCE, installationId: 7, fullName: "acme/evals" }];
  const write = {
    subject: `source:${SOURCE.sourceId}`,
    apply: /** Put the written repository first. */ (rows: RepoSource[] | undefined) => [
      { ...PAGE_SOURCE }, ...(rows ?? []).filter((row) => row.source_id !== PAGE_SOURCE.source_id),
    ],
    matches: /** The replica must carry the write's fields. */ (replica: unknown) =>
      Array.isArray(replica) && replica.some((row) => repoSourceMatches(row, updated)),
  };
  addPendingWrite(repoSourcesWriteKey("alice"), write);
  const { result, rerender } = renderHook(/** Render the pending-write view for a replica snapshot. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: stale },
  });
  expect(result.current).toHaveLength(1);
  rerender({ rows: [{ ...stale[0], installationId: 8, fullName: "acme/renamed" }] });
  expect(result.current).toHaveLength(0);
});

it("keeps a removal over a replica that has not shown the connect", /** A pre-connect snapshot is not evidence of the removal. */ () => {
  markRepoWrite("alice", PAGE_SOURCE, "add");
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  const { result, rerender } = renderHook(/** Render the removal override for a replica snapshot. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [] as ZeroRepoSource[] },
  });
  expect(result.current).toHaveLength(1);
  rerender({ rows: [SOURCE] });
  expect(result.current).toHaveLength(1);
  rerender({ rows: [] });
  expect(result.current).toHaveLength(0);
});

it("confirms a removal after a connect the replica already showed", /** Presence already seen is not needed again after the delete. */ () => {
  markRepoWrite("alice", PAGE_SOURCE, "add");
  const { result, rerender } = renderHook(/** Render the add override for a replica snapshot. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [SOURCE] as ZeroRepoSource[] },
  });
  expect(result.current).toHaveLength(0);
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  rerender({ rows: [] });
  expect(result.current).toHaveLength(0);
});

it("ends an expired add whose source was absent at expiry", /** The first row after an empty snapshot is the add. */ () => {
  vi.useFakeTimers();
  markRepoWrite("alice", PAGE_SOURCE, "add");
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  const changed = [{ ...SOURCE, fullName: "acme/renamed" }];
  const { result, rerender } = renderHook(/** Render the expiry flag for a replica snapshot. */ ({ rows }) => useWriteExpired(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [] as ZeroRepoSource[] },
  });
  expect(result.current).toBe(true);
  rerender({ rows: changed });
  expect(result.current).toBe(false);
  vi.useRealTimers();
});

it("keeps a removal over a row whose source id is still present", /** A renamed source is not absent. */ () => {
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  const changed = [{ ...SOURCE, fullName: "acme/renamed" }];
  const { result, rerender } = renderHook(/** Render the removal override for a replica snapshot. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: changed as ZeroRepoSource[] },
  });
  expect(result.current).toHaveLength(1);
  rerender({ rows: [] });
  expect(result.current).toHaveLength(0);
});

it("confirms a removal at once when no connect preceded it", /** A normal removal sees the row absent. */ () => {
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  const { result } = renderHook(/** Render the removal override for a replica snapshot. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [] as ZeroRepoSource[] },
  });
  expect(result.current).toHaveLength(0);
});

it("confirms a repository removal after seeing the row", /** Absence after presence ends the override. */ () => {
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  const { result, rerender } = renderHook(/** Render the removal override for a replica snapshot. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [SOURCE] },
  });
  expect(result.current).toHaveLength(1);
  rerender({ rows: [] });
  expect(result.current).toHaveLength(0);
});

it("ignores a rejected late write's kind", /** A response that lost the sequence race changes no repository policy state. */ () => {
  markRepoWrite("alice", PAGE_SOURCE, "add", 2);
  markRepoWrite("alice", PAGE_SOURCE, "remove", 1);
  markRepoWrite("alice", PAGE_SOURCE, "remove", 3);
  const { result } = renderHook(/** Render the removal override for an empty replica. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [] as ZeroRepoSource[] },
  });
  expect(result.current).toHaveLength(1);
});

it("forgets repository marks when the store resets", /** The global reset clears the policy state moved out of the store. */ () => {
  markRepoWrite("alice", PAGE_SOURCE, "add");
  clearPendingWrites();
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  const { result } = renderHook(/** Render the removal override for an empty replica. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [] as ZeroRepoSource[] },
  });
  expect(result.current).toHaveLength(0);
});

it("keeps other keys' repository marks on a targeted reset", /** A keyed reset clears only that key's policy state. */ () => {
  markRepoWrite("alice", PAGE_SOURCE, "add");
  clearPendingWrites("profile:alice");
  markRepoWrite("alice", PAGE_SOURCE, "remove");
  const { result } = renderHook(/** Render the removal override for an empty replica. */ ({ rows }) => usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey("alice"), rows), {
    initialProps: { rows: [] as ZeroRepoSource[] },
  });
  expect(result.current).toHaveLength(1);
});
