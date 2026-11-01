import { afterEach, expect, it, vi } from "vitest";

import {
  buildPromptOverlays,
  clearPromptPicks,
  discardPromptFile,
  editInstructions,
  fetchPromptTree,
  pushPullRequest,
  startPullRequest,
  fetchPromptFile,
  fetchPromptListing,
  savePromptFile,
  savePromptPicks,
} from "./prompt-workspaces-client";
import { BENCHMARK, DRAFT, REVISION, TASK, listingWire } from "./prompt-workspaces.test-support";


afterEach(() => {
  vi.unstubAllGlobals();
});

/** Stubs fetch with one response and returns the mock to inspect its call. */
function respond(body: unknown, init: ResponseInit = {}) {
  const fetchMock = vi.fn<typeof fetch>(
    async () =>
      new Response(
        typeof body === "string" || body === null ? body : JSON.stringify(body),
        init,
      ),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

it("maps the listing, keeping each draft's revision and other changes", async () => {
  respond(listingWire());

  const listing = await fetchPromptListing(BENCHMARK);

  expect(listing.fullName).toBe("davidbzyk/code_review_private");
  expect(listing.skills[0]?.files[0]).toEqual({
    path: "src/plugin/skills/review-orchestrator/SKILL.md",
    size: 120,
    edited: true,
    changedUpstream: false,
    digest: `sha256:${"c".repeat(64)}`,
    instructionRecovery: false,
  });
  expect(listing.tasks[0]).toMatchObject({
    taskId: TASK,
    draftId: DRAFT,
    revisionId: REVISION,
    otherChanges: ["tests/test.sh"],
  });
});

/** Missing eligibility metadata on older listings cannot add a draft to prompt arms. */
it.each([true, false, undefined])("maps declared instruction edit eligibility %s", async (edited) => {
  const wire = listingWire();
  respond({ ...wire, tasks: [{ ...wire.tasks[0], instruction_edited: edited }] });
  expect((await fetchPromptListing(BENCHMARK)).tasks[0]?.instructionEdited).toBe(edited ?? false);
});

/** Recovery permission follows the API marker and stays false for older unmarked listings. */
it.each([true, false, undefined])("maps authoritative instruction recovery marker %s", async (marker) => {
  const wire = listingWire();
  respond({ ...wire, unlisted: [{ ...wire.skills[0]!.files[0], path: "evals/tasks/ge-001/steps/legacy/instruction.md",
    instruction_recovery: marker }] });
  const listing = await fetchPromptListing(BENCHMARK);
  expect(listing.unlisted[0]?.instructionRecovery).toBe(marker ?? false);
});

/** Retained old instructions are separate recovery metadata, never current task draft links. */
it("maps an optional rebase conflict with retained instruction identities", async () => {
  const wire = listingWire();
  const instruction = { path: "evals/tasks/ge-001/steps/old/instruction.md", size: 22, edited: true,
    changed_upstream: true, digest: `sha256:${"c".repeat(64)}`, instruction_recovery: true, folder: "evals/tasks/ge-001",
    task_id: TASK, draft_id: DRAFT, revision_id: REVISION };
  respond({ ...wire, tasks: [{ ...wire.tasks[0], task_id: "f07f28e8-da90-4480-8e4e-f9d278a876f3", edited: false, draft_id: null, revision_id: null, other_changes: [] }],
    rebase_conflict: { message: "Retained instruction edits block this reimport", import_id: null, instructions: [instruction] } });
  const listing = await fetchPromptListing(BENCHMARK);
  expect(listing.rebaseConflict).toEqual({ message: "Retained instruction edits block this reimport", importId: null,
    instructions: [{ path: instruction.path, size: 22, edited: true, changedUpstream: true, digest: instruction.digest, instructionRecovery: true,
      folder: instruction.folder, taskId: TASK, draftId: DRAFT, revisionId: REVISION }] });
  expect(listing.tasks[0]).toMatchObject({ taskId: "f07f28e8-da90-4480-8e4e-f9d278a876f3", edited: false, draftId: null, revisionId: null });
  respond(wire);
  expect((await fetchPromptListing(BENCHMARK)).rebaseConflict).toBeNull();
});

/** Keeps step paths when present and falls back to the root path for older listings. */
it("maps executable instruction paths and supports older root-only listings", async () => {
  const wire = listingWire();
  const root = wire.tasks[0]!.path;
  const step = `${wire.tasks[0]!.folder}/steps/review/instruction.md`;
  respond({ ...wire, tasks: [{ ...wire.tasks[0], instruction_paths: [root, step] }] });
  expect((await fetchPromptListing(BENCHMARK)).tasks[0]?.instructionPaths).toEqual([root, step]);
  respond({ ...wire, tasks: [{ ...wire.tasks[0], instruction_paths: undefined }] });
  expect((await fetchPromptListing(BENCHMARK)).tasks[0]?.instructionPaths).toEqual([root]);
});

it("reads and saves a file as plain text under its encoded path", async () => {
  const read = respond("# Orchestrator\n");
  expect(await fetchPromptFile(BENCHMARK, "skills/a b/SKILL.md")).toBe("# Orchestrator\n");
  expect(String(read.mock.calls[0]![0])).toContain(
    `/custom-benchmarks/${BENCHMARK}/prompts/files/skills/a%20b/SKILL.md`,
  );

  const saved = respond({ path: "skills/a b/SKILL.md", edited: true, size: 4, draft_id: null });
  await savePromptFile(BENCHMARK, "skills/a b/SKILL.md", "text");
  const [, init] = saved.mock.calls[0]! as [string, RequestInit];
  expect(init.method).toBe("PUT");
  expect(init.body).toBe("text");
  expect(new Headers(init.headers).get("content-type")).toBe("text/plain");
});

/** Every recovery operation names the exact old draft rather than falling through to a current task. */
it.each(["GET", "PUT", "DELETE"])("fences a recovery %s with its retained draft and revision", async (method) => {
  const recovery = { draftId: DRAFT, revisionId: REVISION };
  const sent = respond(method === "GET" ? "Retained text" : method === "DELETE" ? null : { draft_id: DRAFT, revision_id: REVISION },
    method === "DELETE" ? { status: 204 } : {});
  if (method === "GET") await fetchPromptFile(BENCHMARK, "old/instruction.md", undefined, recovery);
  if (method === "PUT") expect(await savePromptFile(BENCHMARK, "old/instruction.md", "text", recovery)).toEqual(recovery);
  if (method === "DELETE") await discardPromptFile(BENCHMARK, "old/instruction.md", recovery);
  const headers = new Headers((sent.mock.calls[0]![1] as RequestInit).headers);
  expect(headers.get("X-Prompt-Draft-Id")).toBe(DRAFT);
  expect(headers.get("X-Prompt-Revision-Id")).toBe(REVISION);
});

it("sends a bulk edit and maps each outcome", async () => {
  const sent = respond({
    items: [
      {
        task_id: TASK,
        path: "evals/tasks/ge-001/instruction.md",
        edited: false,
        reason: "the text to replace is not in this instruction",
        draft_id: null,
      },
    ],
  });

  const outcomes = await editInstructions(BENCHMARK, {
    op: "replace",
    taskIds: [TASK],
    old: "a",
    new: "b",
  });

  const [, init] = sent.mock.calls[0]! as [string, RequestInit];
  expect(JSON.parse(String(init.body))).toEqual({
    op: "replace",
    task_ids: [TASK],
    old: "a",
    new: "b",
  });
  expect(outcomes[0]).toEqual({
    taskId: TASK,
    path: "evals/tasks/ge-001/instruction.md",
    edited: false,
    reason: "the text to replace is not in this instruction",
    draftId: null,
  });
});

it("builds both overlays and refuses with the server's message", async () => {
  respond({ committed_overlay_id: DRAFT, edited_overlay_id: REVISION, origin_issue_id: DRAFT });
  expect(await buildPromptOverlays(BENCHMARK)).toEqual({
    committedOverlayId: DRAFT,
    editedOverlayId: REVISION,
    originIssueId: DRAFT,
  });

  respond({ detail: "the owner no longer has access to it on GitHub" }, { status: 409 });
  await expect(buildPromptOverlays(BENCHMARK)).rejects.toThrow(/no longer has access/);
});

it("reads the tree and saves or clears the picked prompts", async () => {
  respond({
    commit: "a".repeat(40),
    entries: [
      { path: "src/plugin/skills", kind: "folder", size: 0 },
      { path: "src/plugin/skills/review-orchestrator/SKILL.md", kind: "file", size: 120 },
    ],
  });
  const tree = await fetchPromptTree(BENCHMARK);
  expect(tree.entries[1]).toEqual({
    path: "src/plugin/skills/review-orchestrator/SKILL.md",
    kind: "file",
    size: 120,
  });

  const saved = respond({ skills: ["src/plugin/skills"], files: [] });
  await savePromptPicks(BENCHMARK, { skills: ["src/plugin/skills"], files: [] });
  const [url, init] = saved.mock.calls[0]! as [string, RequestInit];
  expect(String(url)).toContain(`/custom-benchmarks/${BENCHMARK}/prompts/picks`);
  expect(init.method).toBe("PUT");
  expect(JSON.parse(String(init.body))).toEqual({ skills: ["src/plugin/skills"], files: [] });

  const cleared = respond(null, { status: 204 });
  await clearPromptPicks(BENCHMARK);
  expect((cleared.mock.calls[0]! as [string, RequestInit])[1].method).toBe("DELETE");
});

it("starts the GitHub sign-in and pushes with the code it returns", async () => {
  respond({ authorize_url: "https://github.com/login/oauth/authorize?state=pr.x" });
  expect(await startPullRequest(BENCHMARK)).toBe(
    "https://github.com/login/oauth/authorize?state=pr.x",
  );

  const pushed = respond({
    number: 7,
    url: "https://github.com/davidbzyk/code_review_private/pull/7",
    branch: "ge/prompts/abc-1234567",
    commit: "c".repeat(40),
    files: ["src/plugin/skills/review-orchestrator/SKILL.md"],
  });
  const result = await pushPullRequest(BENCHMARK, { code: "c0de", state: "pr.x" });
  const [url, init] = pushed.mock.calls[0]! as [string, RequestInit];
  expect(String(url)).toContain(`/custom-benchmarks/${BENCHMARK}/prompts/pull-request`);
  expect(JSON.parse(String(init.body))).toEqual({ code: "c0de", state: "pr.x" });
  expect(result).toEqual({
    number: 7,
    url: "https://github.com/davidbzyk/code_review_private/pull/7",
    branch: "ge/prompts/abc-1234567",
    commit: "c".repeat(40),
    files: ["src/plugin/skills/review-orchestrator/SKILL.md"],
  });
});
