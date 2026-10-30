import { readFileSync } from "node:fs";
import { afterEach, expect, it, vi } from "vitest";
import { ApiRequestError } from "./client";
import {
  fetchGroupHumanReviews, fetchHumanReview, fetchHumanReviewCandidateEvidence, fetchHumanReviewDocument,
  fetchHumanReviewEvidence, fetchHumanReviewHistory, openHumanReview, saveHumanReview,
} from "./human-reviews-client";

const GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const FIRST = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const SECOND = "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const PATH = `/api/ge/run-groups/${GROUP}/human-review/${TASK}`;

/** Match the personal presentation emitted by HumanReviewRead, with persisted label order. */
function wire() {
  return { group_id: GROUP, task_id: TASK, state: "ready", intended_count: 2, eligible_count: 2,
    unavailable_count: 0, coverage: [{ state: "eligible", count: 2 }], presentation_id: FIRST,
    revision: 0, revealed: false, can_review: true, collection_id: FIRST,
    renderer_policy_version: "html-revision-passive-v2", is_current_policy: true, previously_revealed: false,
    candidates: [{ candidate_id: FIRST, label: "B", notices: [], identity: null },
      { candidate_id: SECOND, label: "A", notices: ["A style rule was removed."], identity: null }], decision: null };
}

/** Return a fresh JSON response for every request. */
function reply(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), { status, headers: { "content-type": "application/json" } });
}

afterEach(() => vi.unstubAllGlobals());

it("reads task readiness in one private group request, including personal reviewed state", async () => {
  const fetch = vi.fn().mockResolvedValue(reply({ group_id: GROUP, can_review: false, tasks: [{ task_id: TASK,
    supported: true, state: "ready", reviewed: true, intended_count: 2, eligible_count: 2, unavailable_count: 0, coverage: [] }] }));
  vi.stubGlobal("fetch", fetch);
  expect(await fetchGroupHumanReviews(GROUP)).toMatchObject({ canReview: false, tasks: [{ taskId: TASK, reviewed: true }] });
  expect(fetch).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledWith(`/api/ge/run-groups/${GROUP}/human-review`, expect.objectContaining({ cache: "no-store" }));
});

it("preserves persisted candidate labels and opaque identities across read and open", async () => {
  const fetch = vi.fn().mockImplementation(async () => reply(wire())); vi.stubGlobal("fetch", fetch);
  const first = await fetchHumanReview(GROUP, TASK);
  const reopened = await openHumanReview(GROUP, TASK);
  expect(reopened.candidates).toEqual(first.candidates);
  expect(reopened.candidates.map((item) => item.label)).toEqual(["B", "A"]);
  expect(fetch.mock.calls.map(([url, init]) => [url, init.method ?? "GET"])).toEqual([
    [PATH, "GET"], [`${PATH}/prepare`, "POST"], [`${PATH}/open`, "POST"],
  ]);
});

it("keeps unfinished evidence in readiness without opening an incomplete comparison", async () => {
  const fetch = vi.fn().mockResolvedValue(reply({ ...wire(), state: "waiting_for_artifacts", presentation_id: null,
    candidates: [], eligible_count: 0 }));
  vi.stubGlobal("fetch", fetch);
  expect(await openHumanReview(GROUP, TASK)).toMatchObject({ state: "waiting_for_artifacts", presentationId: null });
  expect(fetch).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledWith(`${PATH}/prepare`, expect.objectContaining({ method: "POST" }));
});

it.each([
  ["favorite", [FIRST]], ["tie", [FIRST, SECOND]], ["none", []], ["skip", []],
] as const)("sends %s with the exact revision, idempotency key and categorical selections", async (outcome, selected) => {
  const fetch = vi.fn().mockResolvedValue(reply(wire())); vi.stubGlobal("fetch", fetch);
  await saveHumanReview(GROUP, TASK, { presentationId: FIRST, expectedRevision: 3, idempotencyKey: "retained-key", outcome,
    selectedCandidateIds: [...selected], notes: "Human notes" });
  const [path, init] = fetch.mock.calls[0];
  expect(path).toBe(`${PATH}/decision`);
  expect(init.method).toBe("PUT");
  expect(JSON.parse(init.body)).toEqual({ presentation_id: FIRST, expected_revision: 3, idempotency_key: "retained-key", outcome,
    selected_candidate_ids: selected, notes: "Human notes" });
});

it("keeps a stale-save refusal distinct from transport and validation errors", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(reply({ detail: "revision changed" }, 409)));
  await expect(saveHumanReview(GROUP, TASK, { presentationId: FIRST, expectedRevision: 0, idempotencyKey: "same", outcome: "skip",
    selectedCandidateIds: [], notes: "" })).rejects.toMatchObject({ status: 409, message: "revision changed" });
});

it("loads full documents separately from post-decision identity evidence", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(reply({ srcdoc: "<p>Complete document</p>" }))
    .mockResolvedValueOnce(reply({ changes: { text: "explanation" }, provenance: { digest: "retained" }, completion: {} }))
    .mockResolvedValueOnce(reply({ detail: "record a decision before revealing identities" }, 409));
  vi.stubGlobal("fetch", fetch);
  expect(await fetchHumanReviewDocument(GROUP, TASK, FIRST, "redline")).toBe("<p>Complete document</p>");
  expect(await fetchHumanReviewCandidateEvidence(GROUP, TASK, FIRST)).toHaveProperty("changes");
  await expect(fetchHumanReviewEvidence(GROUP, TASK, "export")).rejects.toBeInstanceOf(ApiRequestError);
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([`${PATH}/candidates/${FIRST}/documents/redline`,
    `${PATH}/candidates/${FIRST}/evidence`, `${PATH}/export`]);
});

it("accepts a versioned saved export without manufacturing a numeric preference score", async () => {
  const presentation = { ...wire(), revision: 1, revealed: true, decision: { revision: 1, outcome: "skip",
    selected_candidate_ids: [], notes: "Pause", created_at: "2026-10-30T12:00:00Z" } };
  const payload = { version: 1, reviewer_id: "reviewer", collection_id: FIRST, renderer_policy_version: "html-revision-passive-v2", machine_measures: [], display_policy: { renderer: "html-revision-passive-v2", scrub: "policy" }, task_digest: "task",
    contract_snapshot: { method: "n_way_preference" }, contract_digest: "contract", membership_digest: "members",
    coverage: [], presentation, revisions: [presentation.decision] };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(reply(payload)));
  expect(await fetchHumanReviewEvidence(GROUP, TASK, "export")).toEqual(payload);
});

it("keeps decision outcomes and fields aligned with the generated API contract", () => {
  const contract = JSON.parse(readFileSync("../services/api/openapi.json", "utf8"));
  const schema = contract.components.schemas.HumanReviewSave;
  expect(schema.properties.outcome.enum).toEqual(["favorite", "tie", "none", "skip"]);
  expect(Object.keys(schema.properties).sort()).toEqual([
    "presentation_id", "expected_revision", "idempotency_key", "outcome", "selected_candidate_ids", "notes",
  ].sort());
});

it("loads personal history and scopes an earlier export to its immutable collection", async () => {
  const decision = { revision: 1, outcome: "skip", selected_candidate_ids: [], notes: "Earlier choice", created_at: "2026-10-30T12:00:00Z" };
  const payload = { version: 1, reviewer_id: "reviewer", collection_id: SECOND, renderer_policy_version: "old-policy",
    task_digest: "task", contract_snapshot: {}, contract_digest: "contract", membership_digest: "members",
    display_policy: { renderer: "old-renderer", scrub: "old-scrub" }, coverage: [],
    presentation: { ...wire(), collection_id: SECOND, is_current_policy: false, revision: 1, revealed: true, decision },
    revisions: [decision], machine_measures: [{ projection: { source: "machine", role: "execution_integrity", value: 1 } }] };
  const fetch = vi.fn().mockResolvedValueOnce(reply({ group_id: GROUP, task_id: TASK, previously_revealed: true,
    presentations: [{ collection_id: SECOND, renderer_policy_version: "old-policy", is_current_policy: false,
      presentation_id: FIRST, revision: 1, revealed: true, created_at: decision.created_at, decision }] }))
    .mockResolvedValueOnce(reply(payload));
  vi.stubGlobal("fetch", fetch);
  expect(await fetchHumanReviewHistory(GROUP, TASK)).toMatchObject({ previouslyRevealed: true,
    presentations: [{ collectionId: SECOND, isCurrentPolicy: false, decision: { outcome: "skip" } }] });
  expect(await fetchHumanReviewEvidence(GROUP, TASK, "export", undefined, SECOND)).toEqual(payload);
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([`${PATH}/history`, `${PATH}/export?collection_id=${SECOND}`]);
});
