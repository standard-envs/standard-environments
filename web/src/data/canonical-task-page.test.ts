import { expect, it } from "vitest";

import { factsCompleteFor, zeroPageFacts } from "./canonical-task-page";

it("treats a partial facts map as incomplete", /** A successful response that omits a task is not an answer. */ () => {
  const fact = { taskId: "a", runCount: 1, gradedTrialCount: 2 };
  expect(factsCompleteFor(["a"], new Map([["a", fact]]))).toBe(true);
  expect(factsCompleteFor(["a", "b"], new Map([["a", fact]]))).toBe(false);
  expect(factsCompleteFor(["a"], undefined)).toBe(false);
});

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
