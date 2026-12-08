import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { ZeroRepoSource } from "@/lib/zero-reads";
import { useFreeRepoSets } from "./repo-imports";

/** The replica's repository rows for this test. */
const replica = vi.hoisted(() => ({ sources: undefined as ZeroRepoSource[] | undefined }));

vi.mock("@/lib/zero-reads", () => ({
  REPO_IMPORTS_WINDOW: 20,
  useZeroRepoSources: /** The rows this test holds. */ () => replica.sources,
  useZeroRepoImports: /** Unused here; leave imports on REST. */ () => undefined,
}));

import { IdentityProvider } from "@/lib/identity";

const IDENTITY = {
  userId: "alice",
  displayName: "Alice",
  role: "contributor" as const,
  canReview: false,
};

const SOURCE: ZeroRepoSource = {
  sourceId: "11111111-1111-4111-8111-111111111111",
  ownerId: "alice",
  installationId: 7,
  githubRepoId: 9,
  fullName: "acme/evals",
  defaultBranch: "main",
  manifestPath: "se.toml",
  createdAt: 1_700_000_000_000,
  snapshot: {
    status: "found",
    commit: "a",
    reason: null,
    sets: [
      { path: "evals/one/se.toml", status: "found", reason: null },
      { path: "evals/two/se.toml", status: "found", reason: null },
    ],
  },
  snapshotStaleAt: null,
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

beforeEach(() => {
  replica.sources = undefined;
});

afterEach(() => {
  vi.unstubAllGlobals();
});

it("lists free sets from a current snapshot with no manifest read", async () => {
  replica.sources = [SOURCE];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);

  const { result } = renderHook(() => useFreeRepoSets(true), { wrapper });

  await waitFor(() => expect(result.current.free).toHaveLength(2));
  expect(result.current.free.map((entry) => entry.set.path)).toEqual([
    "evals/one/se.toml",
    "evals/two/se.toml",
  ]);
  expect(fetchMock).not.toHaveBeenCalled();
});
