import { afterEach, expect, it, vi } from "vitest";
import { z } from "zod";

import { ApiRequestError } from "./client";
import {
  fetchCommittedEvalFile,
  fetchCommittedEvalTree,
  repoSourcesKeys,
  shouldRetryCommittedEval,
  type CommittedEvalTarget,
} from "./repo-sources-client";

const REV = "a".repeat(40);
const TARGET_BY_ID: CommittedEvalTarget = {
  path: "evals/close_duplicates",
  repositoryId: 47,
  repository: null,
};
const TARGET_LEGACY: CommittedEvalTarget = {
  path: "evals/close_duplicates",
  repositoryId: null,
  repository: "example-org/notes",
};

/** Stub global fetch returning *status* and JSON *body* and record requested URLs. */
function mockFetch(status: number, body: unknown) {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      calls.push(String(input));
      return new Response(JSON.stringify(body), { status });
    }),
  );
  return calls;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("reads a committed eval tree using repository_id alone when present and parses the response", async () => {
  const calls = mockFetch(200, {
    source_id: "00000000-0000-4000-8000-000000000099",
    full_name: "example-org/notes",
    path: "evals/close_duplicates",
    revision: REV,
    files: [{ path: "task/instruction.md", size: 42 }],
  });

  const tree = await fetchCommittedEvalTree(TARGET_BY_ID);
  const url = new URL(calls[0] ?? "", "http://localhost");
  expect(url.pathname).toBe("/api/ge/repo-sources/eval-tree");
  expect(Object.fromEntries(url.searchParams)).toEqual({
    path: "evals/close_duplicates",
    repository_id: "47",
  });
  expect(tree.revision).toBe(REV);
  expect(tree.files).toEqual([{ path: "task/instruction.md", size: 42 }]);
});

it("falls back to repository name for legacy receipts and forwards revision and file", async () => {
  const calls = mockFetch(200, {
    path: "task/tests/test_outputs.py",
    size: 88,
    binary: false,
    truncated: false,
    text: "assert True",
  });

  const file = await fetchCommittedEvalFile(TARGET_LEGACY, REV, "task/tests/test_outputs.py");
  const url = new URL(calls[0] ?? "", "http://localhost");
  expect(url.pathname).toBe("/api/ge/repo-sources/eval-tree/file");
  expect(Object.fromEntries(url.searchParams)).toEqual({
    path: "evals/close_duplicates",
    repository: "example-org/notes",
    revision: REV,
    file: "task/tests/test_outputs.py",
  });
  expect(file).toEqual({
    path: "task/tests/test_outputs.py",
    size: 88,
    binary: false,
    truncated: false,
    text: "assert True",
  });
  expect(repoSourcesKeys.evalTree("u1", TARGET_LEGACY)).toEqual([
    "repo-sources",
    "u1",
    "eval-tree",
    "evals/close_duplicates",
    null,
    "example-org/notes",
  ]);
  expect(repoSourcesKeys.evalFiles("u1", TARGET_BY_ID)).toEqual([
    "repo-sources",
    "u1",
    "eval-file",
    "evals/close_duplicates",
    47,
    null,
  ]);
  expect(repoSourcesKeys.evalFile("u1", TARGET_BY_ID, REV, "task/instruction.md")).toEqual([
    "repo-sources",
    "u1",
    "eval-file",
    "evals/close_duplicates",
    47,
    null,
    REV,
    "task/instruction.md",
  ]);
});

it("throws ApiRequestError with server detail on 409 revision drift and rejects non-40-hex revision", async () => {
  mockFetch(409, { detail: "main has moved to " + "b".repeat(40) });
  await expect(fetchCommittedEvalFile(TARGET_BY_ID, REV, "task/instruction.md")).rejects.toMatchObject({
    name: "ApiRequestError",
    status: 409,
    message: "main has moved to " + "b".repeat(40),
  } satisfies Partial<ApiRequestError>);

  mockFetch(200, {
    source_id: "00000000-0000-4000-8000-000000000099",
    full_name: "example-org/notes",
    path: "evals/close_duplicates",
    revision: "not-a-sha",
    files: [],
  });
  await expect(fetchCommittedEvalTree(TARGET_BY_ID)).rejects.toThrow();
});

it("retries committed-eval reads once only on transient 5xx/408/429 or network errors, never 4xx or ZodError", () => {
  for (const status of [400, 401, 403, 404, 409, 422]) {
    expect(shouldRetryCommittedEval(0, new ApiRequestError("client error", status))).toBe(false);
  }
  const zodErr = z.string().safeParse(123).error!;
  expect(shouldRetryCommittedEval(0, zodErr)).toBe(false);

  for (const status of [408, 429, 500, 502, 503]) {
    expect(shouldRetryCommittedEval(0, new ApiRequestError("transient", status))).toBe(true);
    expect(shouldRetryCommittedEval(1, new ApiRequestError("transient", status))).toBe(false);
  }
  expect(shouldRetryCommittedEval(0, new TypeError("Failed to fetch"))).toBe(true);
  expect(shouldRetryCommittedEval(1, new TypeError("Failed to fetch"))).toBe(false);
});
