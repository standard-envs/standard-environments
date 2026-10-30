import { z } from "zod";
import { API_BASE_URL } from "@/lib/api-base";
import { ApiRequestError, requestErrorDetail } from "./client";

const outcomeSchema = z.enum(["favorite", "tie", "none", "skip"]);
const decisionWireSchema = z.object({
  revision: z.number().int().nonnegative(), outcome: outcomeSchema,
  selected_candidate_ids: z.array(z.string().uuid()), notes: z.string(), created_at: z.string(),
});
export const humanReviewWireSchema = z.object({
  group_id: z.string().uuid(), task_id: z.string().uuid(), state: z.string(),
  intended_count: z.number().int().nonnegative(), eligible_count: z.number().int().nonnegative(),
  unavailable_count: z.number().int().nonnegative(), coverage: z.array(z.record(z.string(), z.unknown())),
  collection_id: z.string().uuid().nullable(), renderer_policy_version: z.string().nullable(),
  is_current_policy: z.boolean(), previously_revealed: z.boolean(),
  presentation_id: z.string().uuid().nullable(), revision: z.number().int().nonnegative(),
  revealed: z.boolean(), can_review: z.boolean(),
  candidates: z.array(z.object({ candidate_id: z.string().uuid(), label: z.string(),
    notices: z.array(z.string()), identity: z.record(z.string(), z.unknown()).nullable() })),
  decision: decisionWireSchema.nullable(),
});
const groupWireSchema = z.object({
  group_id: z.string().uuid(), can_review: z.boolean(), tasks: z.array(z.object({
    task_id: z.string().uuid(), supported: z.boolean(), state: z.string(), reviewed: z.boolean(),
    intended_count: z.number().int().nonnegative(), eligible_count: z.number().int().nonnegative(),
    unavailable_count: z.number().int().nonnegative(),
    coverage: z.array(z.object({ state: z.string(), reason: z.string().nullable(), count: z.number().int().nonnegative() })),
  })),
});
const exportWireSchema = z.object({
  version: z.literal(1), reviewer_id: z.string(), collection_id: z.string().uuid(), renderer_policy_version: z.string(),
  task_digest: z.string(), contract_snapshot: z.record(z.string(), z.unknown()),
  contract_digest: z.string(), membership_digest: z.string(), display_policy: z.record(z.string(), z.unknown()),
  coverage: z.array(z.record(z.string(), z.unknown())), presentation: humanReviewWireSchema,
  revisions: z.array(decisionWireSchema), machine_measures: z.array(z.record(z.string(), z.unknown())),
});
const historyWireSchema = z.object({
  group_id: z.string().uuid(), task_id: z.string().uuid(), previously_revealed: z.boolean(),
  presentations: z.array(z.object({ collection_id: z.string().uuid(), renderer_policy_version: z.string(),
    is_current_policy: z.boolean(), presentation_id: z.string().uuid(), revision: z.number().int().nonnegative(),
    revealed: z.boolean(), created_at: z.string(), decision: decisionWireSchema.nullable() })),
});

/** Convert the validated API presentation without deriving or sorting blind labels. */
export function humanReviewFromWire(wire: z.infer<typeof humanReviewWireSchema>) {
  return {
    groupId: wire.group_id, taskId: wire.task_id, state: wire.state,
    intendedCount: wire.intended_count, eligibleCount: wire.eligible_count,
    unavailableCount: wire.unavailable_count, coverage: wire.coverage,
    collectionId: wire.collection_id, rendererPolicyVersion: wire.renderer_policy_version,
    isCurrentPolicy: wire.is_current_policy, previouslyRevealed: wire.previously_revealed,
    presentationId: wire.presentation_id, revision: wire.revision, revealed: wire.revealed,
    canReview: wire.can_review,
    candidates: wire.candidates.map((candidate) => ({ candidateId: candidate.candidate_id,
      label: candidate.label, notices: candidate.notices, identity: candidate.identity })),
    decision: wire.decision && { revision: wire.decision.revision, outcome: wire.decision.outcome,
      selectedCandidateIds: wire.decision.selected_candidate_ids, notes: wire.decision.notes,
      createdAt: wire.decision.created_at },
  };
}
export type HumanReview = ReturnType<typeof humanReviewFromWire>;
export type HumanReviewOutcome = z.infer<typeof outcomeSchema>;
export type HumanReviewExport = z.infer<typeof exportWireSchema>;
export type HumanReviewDocument = "original" | "revised" | "redline";
export interface HumanReviewSave {
  presentationId: string; expectedRevision: number; idempotencyKey: string; outcome: HumanReviewOutcome;
  selectedCandidateIds: string[]; notes: string;
}

/** Scope personal projections to the signed-in identity; events invalidate the group prefix. */
export const humanReviewKeys = {
  /** Invalidate one identity's complete review projection for a group. */
  group: (userId: string, groupId: string) => ["human-review", userId, groupId] as const,
  /** Isolate a frozen task presentation and its lazy document reads. */
  task: (userId: string, groupId: string, taskId: string) => ["human-review", userId, groupId, taskId] as const,
};

/** Read private review data through the authenticated bridge without a persistent browser cache. */
async function request(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...init, cache: "no-store", headers: init?.body ? { "content-type": "application/json" } : undefined,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new ApiRequestError(requestErrorDetail(payload, response.status, "Human review"), response.status);
  return payload;
}

/** Resolve one task's group-scoped command path. */
function taskPath(groupId: string, taskId: string): string {
  return `/run-groups/${encodeURIComponent(groupId)}/human-review/${encodeURIComponent(taskId)}`;
}

/** Read every task's readiness in one request for an expanded group. */
export async function fetchGroupHumanReviews(groupId: string, signal?: AbortSignal) {
  const wire = groupWireSchema.parse(await request(`/run-groups/${encodeURIComponent(groupId)}/human-review`, { signal }));
  return { groupId: wire.group_id, canReview: wire.can_review, tasks: wire.tasks.map((task) => ({
    taskId: task.task_id, supported: task.supported, state: task.state, reviewed: task.reviewed, intendedCount: task.intended_count,
    eligibleCount: task.eligible_count, unavailableCount: task.unavailable_count, coverage: task.coverage,
  })) };
}

/** Read a reviewer's existing presentation and saved decision. */
export async function fetchHumanReview(groupId: string, taskId: string, signal?: AbortSignal): Promise<HumanReview> {
  return humanReviewFromWire(humanReviewWireSchema.parse(await request(taskPath(groupId, taskId), { signal })));
}

/** Prepare retained evidence and reuse the reviewer's frozen randomized presentation. */
export async function openHumanReview(groupId: string, taskId: string): Promise<HumanReview> {
  const path = taskPath(groupId, taskId);
  const prepared = humanReviewFromWire(humanReviewWireSchema.parse(await request(`${path}/prepare`, { method: "POST" })));
  if (prepared.state !== "ready") return prepared;
  return humanReviewFromWire(humanReviewWireSchema.parse(await request(`${path}/open`, { method: "POST" })));
}

/** Save an authenticated categorical decision against the displayed revision. */
export async function saveHumanReview(groupId: string, taskId: string, input: HumanReviewSave): Promise<HumanReview> {
  const payload = await request(`${taskPath(groupId, taskId)}/decision`, { method: "PUT", body: JSON.stringify({
    presentation_id: input.presentationId, expected_revision: input.expectedRevision, idempotency_key: input.idempotencyKey,
    outcome: input.outcome, selected_candidate_ids: input.selectedCandidateIds, notes: input.notes,
  }) });
  return humanReviewFromWire(humanReviewWireSchema.parse(payload));
}

/** Fetch one complete sanitized display only when its reader tab is selected. */
export async function fetchHumanReviewDocument(groupId: string, taskId: string, candidateId: string, document: HumanReviewDocument, signal?: AbortSignal): Promise<string> {
  const payload = await request(`${taskPath(groupId, taskId)}/candidates/${encodeURIComponent(candidateId)}/documents/${document}`, { signal });
  return z.object({ srcdoc: z.string() }).parse(payload).srcdoc;
}

/** Read identity evidence only after the server has accepted a decision, including skip. */
export async function fetchHumanReviewEvidence(groupId: string, taskId: string, kind: "reveal" | "export", signal?: AbortSignal, collectionId?: string): Promise<HumanReviewExport> {
  const query = collectionId ? `?collection_id=${encodeURIComponent(collectionId)}` : "";
  return exportWireSchema.parse(await request(`${taskPath(groupId, taskId)}/${kind}${query}`, { signal }));
}

/** Fetch candidate explanations and provenance only after a recorded decision. */
export async function fetchHumanReviewCandidateEvidence(groupId: string, taskId: string, candidateId: string, signal?: AbortSignal) {
  const payload = await request(`${taskPath(groupId, taskId)}/candidates/${encodeURIComponent(candidateId)}/evidence`, { signal });
  return z.object({ changes: z.unknown(), provenance: z.unknown(), completion: z.unknown() }).parse(payload);
}


/** Read the caller's earlier display versions without fetching their obsolete HTML. */
export async function fetchHumanReviewHistory(groupId: string, taskId: string, signal?: AbortSignal) {
  const wire = historyWireSchema.parse(await request(`${taskPath(groupId, taskId)}/history`, { signal }));
  return { previouslyRevealed: wire.previously_revealed, presentations: wire.presentations.map((item) => ({
    collectionId: item.collection_id, rendererPolicyVersion: item.renderer_policy_version,
    isCurrentPolicy: item.is_current_policy, presentationId: item.presentation_id, revision: item.revision,
    revealed: item.revealed, createdAt: item.created_at, decision: item.decision,
  })) };
}
