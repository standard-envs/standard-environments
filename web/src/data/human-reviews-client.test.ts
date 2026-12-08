import { readFileSync } from "node:fs";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { ApiRequestError } from "./client";
import { queryKeys } from "./hooks";
import { invalidatePreferenceReads, runKeys } from "./runs-hooks";
import {
  fetchHumanReview, fetchHumanReviewCandidateEvidence, fetchHumanReviewDocument,
  fetchHumanReviewEvidence, fetchRunHumanReview, humanReviewKeys,
  openHumanReview, saveHumanReview,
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
    revision: 0, revealed: false, can_review: true, collection_id: FIRST, round_number: 1,
    candidates: [{ candidate_id: FIRST, label: "B", task_id: TASK, version: 1, notices: [], identity: null },
      { candidate_id: SECOND, label: "A", task_id: TASK, version: 1, notices: ["A style rule was removed."], identity: null }], decision: null };
}

/** Return a fresh JSON response for every request. */
function reply(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), { status, headers: { "content-type": "application/json" } });
}

afterEach(() => vi.unstubAllGlobals());

it("reads a graded run's task review in one private request that names its group", async () => {
  const fetch = vi.fn().mockResolvedValue(reply(wire())); vi.stubGlobal("fetch", fetch);
  expect(await fetchRunHumanReview(SECOND)).toMatchObject({ groupId: GROUP, taskId: TASK, presentationId: FIRST });
  expect(fetch).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledWith(`/api/ge/runs/${SECOND}/human-review`, expect.objectContaining({ cache: "no-store" }));
});

it("preserves persisted candidate labels and opaque identities across read and open", async () => {
  const fetch = vi.fn().mockImplementation(async () => reply(wire())); vi.stubGlobal("fetch", fetch);
  const first = await fetchHumanReview(GROUP, TASK);
  const reopened = await openHumanReview(GROUP, TASK);
  expect(reopened.candidates).toEqual(first.candidates);
  expect(reopened.candidates.map((item) => item.label)).toEqual(["B", "A"]);
  expect(fetch.mock.calls.map(([url, init]) => [url, init.method ?? "GET"])).toEqual([
    [PATH, "GET"], [`${PATH}/open`, "POST"],
  ]);
});

it("opens a prepared comparison without asking the API to prepare one", async () => {
  const fetch = vi.fn().mockResolvedValue(reply(wire())); vi.stubGlobal("fetch", fetch);
  await openHumanReview(GROUP, TASK);
  expect(fetch).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledWith(`${PATH}/open`, expect.objectContaining({ method: "POST" }));
});

it.each([
  ["favorite", [FIRST]], ["tie", [FIRST, SECOND]], ["none", []], ["skip", []],
] as const)("sends %s with the exact revision, idempotency key and categorical selections", async (outcome, selected) => {
  const fetch = vi.fn().mockResolvedValue(reply(wire())); vi.stubGlobal("fetch", fetch);
  await saveHumanReview(GROUP, TASK, { presentationId: FIRST, expectedRevision: 3, idempotencyKey: "retained-key", outcome,
    selectedCandidateIds: [...selected], notes: "Human notes", shownTaskIds: [TASK] });
  const [path, init] = fetch.mock.calls[0];
  expect(path).toBe(`${PATH}/decision`);
  expect(init.method).toBe("PUT");
  expect(JSON.parse(init.body)).toEqual({ presentation_id: FIRST, expected_revision: 3, idempotency_key: "retained-key", outcome,
    selected_candidate_ids: selected, notes: "Human notes", shown_task_ids: [TASK] });
});

it("keeps a stale-save refusal distinct from transport and validation errors", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(reply({ detail: "revision changed" }, 409)));
  await expect(saveHumanReview(GROUP, TASK, { presentationId: FIRST, expectedRevision: 0, idempotencyKey: "same", outcome: "skip",
    selectedCandidateIds: [], notes: "", shownTaskIds: [TASK] })).rejects.toMatchObject({ status: 409, message: "revision changed" });
});

it("loads full documents separately from post-decision identity evidence", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(new Response("<p>Complete document</p>", { headers: { "content-type": "text/plain" } }))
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
    selected_candidate_ids: [], notes: "Pause", shown_task_ids: [], created_at: "2026-10-30T12:00:00Z" } };
  const payload = { version: 1, reviewer_id: "reviewer", collection_id: FIRST, renderer_policy_version: "html-revision-passive-v2", machine_measures: [], task_digest: "task",
    task_org: "writing-article", task_name: "editorial-workflow",
    contract_snapshot: { method: "n_way_preference" }, contract_digest: "contract", membership_digest: "members",
    coverage: [], presentation, revisions: [presentation.decision] };
  const fetch = vi.fn().mockResolvedValue(reply(payload));
  vi.stubGlobal("fetch", fetch);
  expect(await fetchHumanReviewEvidence(GROUP, TASK, "export", FIRST)).toEqual(payload);
  // The held round travels with the export, so a reader behind the newest round exports its own.
  expect(fetch.mock.calls[0][0]).toBe(`${PATH}/export?collection_id=${FIRST}`);
});

it("accepts an export whose contract the reader cannot open", async () => {
  const payload = { version: 1, reviewer_id: "reviewer", collection_id: FIRST, renderer_policy_version: "html-revision-passive-v2", machine_measures: [],
    task_org: "writing-article", task_name: "editorial-workflow",
    task_digest: null, contract_snapshot: null, contract_digest: null, membership_digest: "members",
    coverage: [], presentation: wire(), revisions: [] };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(reply(payload)));
  expect(await fetchHumanReviewEvidence(GROUP, TASK, "export")).toEqual(payload);
});

it("keeps decision outcomes and fields aligned with the generated API contract", () => {
  const contract = JSON.parse(readFileSync("../services/api/openapi.json", "utf8"));
  const schema = contract.components.schemas.HumanReviewSave;
  expect(schema.properties.outcome.enum).toEqual(["favorite", "tie", "none", "skip"]);
  expect(Object.keys(schema.properties).sort()).toEqual([
    "presentation_id", "expected_revision", "idempotency_key", "outcome", "selected_candidate_ids", "notes", "shown_task_ids",
  ].sort());
});

it("refreshes every read that counts saved decisions after a save, and nothing else", async () => {
  const client = new QueryClient();
  const counted = [runKeys.list("reviewer", {}), ["runs", "task-scroll", "reviewer", TASK, false],
    queryKeys.taskRuns(TASK, "reviewer"), humanReviewKeys.trial("reviewer", FIRST)];
  const untouched = [humanReviewKeys.document("reviewer", FIRST), ["trial", FIRST, "traces", "reviewer"],
    runKeys.trialSummary("reviewer", FIRST), runKeys.trialSummaries("reviewer", [FIRST])];
  for (const key of [...counted, ...untouched]) client.setQueryData(key, 1);
  await invalidatePreferenceReads(client);
  expect(counted.map((key) => client.getQueryState(key)?.isInvalidated)).toEqual([true, true, true, true]);
  expect(untouched.map((key) => client.getQueryState(key)?.isInvalidated)).toEqual([false, false, false, false]);
});

it("names a key prefix the benchmark cache leaves alone on every refresh after a save", async () => {
  // Preference invalidations must never name a benchmark query key.
  const client = new QueryClient();
  const keys: unknown[] = [];
  const original = client.invalidateQueries.bind(client);
  client.invalidateQueries = ((filters, options) => {
    keys.push(filters?.queryKey);
    return original(filters, options);
  }) as typeof client.invalidateQueries;
  await invalidatePreferenceReads(client);
  expect(keys.length).toBeGreaterThan(0);
  for (const key of keys) {
    expect(Array.isArray(key) && key.length > 0 && key[0] !== "custom-benchmarks" && key[0] !== "datasets").toBe(true);
  }
});
