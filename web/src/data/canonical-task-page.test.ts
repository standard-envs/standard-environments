import { expect, it, vi } from "vitest";

vi.mock("@/lib/zero-reads", /** Unit facts need no replica connection. */ () => ({
  isZeroRevoked: vi.fn(), useZeroCanonicalMemberPage: vi.fn(), useZeroReadRevokedAt: vi.fn(),
}));

import { zeroPageFacts } from "./canonical-task-page";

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
});
