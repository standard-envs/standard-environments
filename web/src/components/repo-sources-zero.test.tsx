import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import type { ZeroRepoSource } from "@/lib/zero-reads";

/** The replica's repository rows for this test. */
const replica = vi.hoisted(() => ({ sources: undefined as ZeroRepoSource[] | undefined }));

vi.mock("@/lib/zero-reads", () => ({ useZeroRepoSources: /** The rows this test holds. */ () => replica.sources }));

import { IdentityProvider } from "@/lib/identity";

import { useRepoSources } from "./repo-imports";

const IDENTITY = { userId: "alice", displayName: "Alice", role: "contributor" as const, canReview: false };
const SOURCE: ZeroRepoSource = { sourceId: "11111111-1111-4111-8111-111111111111", ownerId: "alice", installationId: 7,
  githubRepoId: 9, fullName: "acme/evals", defaultBranch: "main", manifestPath: "se.toml", createdAt: 1_700_000_000_000,
  benchmarks: [{ benchmarkId: "22222222-2222-4222-8222-222222222222", sourceId: "11111111-1111-4111-8111-111111111111",
    manifestPath: "se.toml", importId: null }] };

/** A query client and a signed-in identity around each hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <IdentityProvider initialIdentity={IDENTITY}>{children}</IdentityProvider>
    </QueryClientProvider>
  );
}

beforeEach(/** Start each test with no replica rows. */ () => {
  replica.sources = undefined;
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
