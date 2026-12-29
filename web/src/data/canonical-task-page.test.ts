import { createElement, type ReactNode } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

vi.mock("@/lib/zero-reads", /** Unit facts need no replica connection. */ () => ({
  isZeroRevoked: vi.fn(), useZeroCanonicalMemberPage: vi.fn(), useZeroReadRevokedAt: vi.fn(),
}));
vi.mock("@/lib/live-events", /** No live subscription in a unit test. */ async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/live-events")>(), useLiveSubjects: /** No-op. */ () => {},
}));

import { useZeroCanonicalMemberPage } from "@/lib/zero-reads";

import { useCanonicalTaskPage, zeroPageFacts } from "./canonical-task-page";
import * as datasetApi from "./dataset-client";

afterEach(/** Unmount each rendered hook and restore spies. */ () => { cleanup(); vi.restoreAllMocks(); });

it("resolves stored Zero facts in user, evidence, baseline order", /** Prefer `user:<id>` over `audience:evidence` over signed-in baseline, returning undefined when fields are incomplete. */ () => {
  const base = {
    datasetId: "d", ordinal: 0, taskId: "t1", taskDigest: "dig", org: "o", name: "n", title: "T",
    tags: [], appSlugs: [], visibility: "benchmark", provenance: "benchmark_reference",
    state: "accepted", version: 1, digest: "dig", createdAt: 0, searchText: "n t",
    signedInRunCount: 2, signedInGradedTrialCount: 3,
    runReadiness: { runnable: true, admission: "accepted", reason: null },
  };
  const resolved = zeroPageFacts("alice", [
    { ...base, taskId: "t1", viewerCounts: [{ key: "audience:evidence", runCount: 5, gradedTrialCount: 6 }, { key: "user:alice", runCount: 8, gradedTrialCount: 9 }] },
    { ...base, ordinal: 1, taskId: "t2", viewerCounts: [{ key: "audience:evidence", runCount: 5, gradedTrialCount: 6 }] },
    { ...base, ordinal: 2, taskId: "t3", viewerCounts: [] },
    { ...base, ordinal: 3, taskId: "t4", viewerCounts: [{ key: "user:alice", runCount: 0, gradedTrialCount: 0 }] },
    { ...base, ordinal: 4, taskId: "t5", viewerCounts: [{ key: "audience:evidence", runCount: 0, gradedTrialCount: 0 }] },
  ]);
  expect(resolved?.get("t1")).toMatchObject({ runCount: 8, gradedTrialCount: 9, runReadiness: { runnable: true, admission: "accepted", reason: null } });
  expect(resolved?.get("t2")).toMatchObject({ runCount: 5, gradedTrialCount: 6 });
  expect(resolved?.get("t3")).toMatchObject({ runCount: 2, gradedTrialCount: 3 });
  expect(resolved?.get("t4")).toMatchObject({ runCount: 0, gradedTrialCount: 0 });
  expect(resolved?.get("t5")).toMatchObject({ runCount: 0, gradedTrialCount: 0 });
  expect(zeroPageFacts("alice", [{ ...base, runReadiness: null }])).toBeUndefined();
  expect(zeroPageFacts("alice", [{ ...base, signedInRunCount: undefined }])).toBeUndefined();
  expect(zeroPageFacts("alice", [{ ...base, signedInGradedTrialCount: undefined }])).toBeUndefined();
  expect(zeroPageFacts("alice", [{ ...base, forkedFromDigest: "sha256:parent" }])).toBeUndefined();
});


it("uses the ready viewer fork fact, preserving snake-case origin and explicit null", /** Stored lineage facts include permission-sensitive update state. */ () => {
  const base = {
    datasetId: "d", ordinal: 0, taskId: "fork", taskDigest: "dig", org: "o", name: "n", title: "T",
    tags: [], appSlugs: [], visibility: "benchmark", provenance: "benchmark_reference",
    state: "accepted", version: 1, digest: "dig", createdAt: 0, searchText: "n t",
    signedInRunCount: 2, signedInGradedTrialCount: 3, forkedFromDigest: "parent",
    runReadiness: { runnable: false, admission: "blocked", reason: "image" },
  };
  const fact = {
    ready: true, sourceBenchmark: "acme/source", viewerOrigins: [
      { viewerId: "bob", origin: { version: 9, latest_version: 10, can_update: true } },
      { viewerId: "alice", origin: { version: 1, latest_version: 3, can_update: false } },
    ],
  };
  expect(zeroPageFacts("alice", [{ ...base, forkFacts: fact }])?.get("fork")).toMatchObject({
    sourceBenchmark: "acme/source", forkOrigin: { version: 1, latestVersion: 3, canUpdate: false },
    runCount: 2, gradedTrialCount: 3, runReadiness: base.runReadiness,
  });
  expect(zeroPageFacts("alice", [{ ...base, forkFacts: {
    ready: true, sourceBenchmark: null, viewerOrigins: [{ viewerId: "alice", origin: null }],
  } }])?.get("fork")).toMatchObject({ sourceBenchmark: null, forkOrigin: null });
  for (const forkFacts of [undefined, null, { ...fact, ready: false }, { ...fact, sourceBenchmark: undefined },
    { ...fact, viewerOrigins: [] }, { ...fact, viewerOrigins: [{ viewerId: "bob", origin: null }] },
    { ...fact, viewerOrigins: [{ viewerId: "alice" }] }]) {
    expect(zeroPageFacts("alice", [{ ...base, forkFacts }])).toBeUndefined();
  }
  // Custom members opt out of inline fork facts without turning pending facts into known nulls.
  const withoutForkFacts = zeroPageFacts("alice", [{ ...base, forkFacts: undefined }], { requireForkFacts: false })?.get("fork");
  expect(withoutForkFacts).toMatchObject({ runCount: 2, gradedTrialCount: 3, runReadiness: base.runReadiness });
  expect(withoutForkFacts?.sourceBenchmark).toBeUndefined();
  expect(withoutForkFacts?.forkOrigin).toBeUndefined();
});

it("hands Zero the words with only pinned separators trimmed and REST the raw search", /** `split_words` keeps U+FEFF and splits on NUL, U+0085 and U+001C, so REST and Zero filter the same tasks. */ async () => {
  const datasetId = "33333333-3333-4333-8333-333333333333";
  vi.mocked(useZeroCanonicalMemberPage).mockReturnValue(undefined);
  const fetchPage = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });
  for (const [q, zeroQ] of [["\u0000\uFEFFDog\u0085", "\uFEFFDog"], ["\uFEFF", "\uFEFF"], ["\u0000\u0085\u001c", undefined]] as const) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    /** Wrap the hook in its own client. */
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children);
    const query = { datasetId, q, limit: 50, offset: 0 };
    renderHook(/** One Tasks page read. */ () => useCanonicalTaskPage("alice", query, true, false), { wrapper });
    expect(vi.mocked(useZeroCanonicalMemberPage).mock.lastCall?.[0]).toEqual({
      datasetId, after: undefined, limit: 50, ...(zeroQ === undefined ? {} : { q: zeroQ }),
    });
    await waitFor(/** The fallback asks REST with the search as typed. */ () =>
      expect(fetchPage).toHaveBeenLastCalledWith({ ...query, includeMemberCounts: true }, expect.anything()));
    cleanup();
  }
});
