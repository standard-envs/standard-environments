import type { QueryClient } from "@tanstack/react-query";
import { z } from "zod";
import { API_BASE_URL } from "@/lib/api-base";
import { humanPreferenceWireSchema } from "@/lib/human-preference";
import { ApiRequestError, requestErrorDetail } from "./client";
import { queryKeys } from "./hooks";
import { runKeys } from "./runs-hooks";

const outcomeSchema = z.enum(["favorite", "tie", "none", "skip"]);
const decisionWireSchema = z.object({
  revision: z.number().int().nonnegative(), outcome: outcomeSchema,
  selected_candidate_ids: z.array(z.string().uuid()), notes: z.string(),
  shown_task_ids: z.array(z.string().uuid()), created_at: z.string(),
});
export const humanReviewWireSchema = z.object({
  group_id: z.string().uuid(), task_id: z.string().uuid(), state: z.string(),
  intended_count: z.number().int().nonnegative(), eligible_count: z.number().int().nonnegative(),
  unavailable_count: z.number().int().nonnegative(), coverage: z.array(z.record(z.string(), z.unknown())),
  collection_id: z.string().uuid().nullable(), round_number: z.number().int().positive().nullable(),
  presentation_id: z.string().uuid().nullable(), revision: z.number().int().nonnegative(),
  revealed: z.boolean(), can_review: z.boolean(),
  candidates: z.array(z.object({ candidate_id: z.string().uuid(), label: z.string(),
    task_id: z.string().uuid(), version: z.number().int().positive(),
    notices: z.array(z.string()), identity: z.record(z.string(), z.unknown()).nullable() })),
  decision: decisionWireSchema.nullable(),
});
const exportWireSchema = z.object({
  version: z.literal(1), reviewer_id: z.string(), collection_id: z.string().uuid(), renderer_policy_version: z.string(),
  task_org: z.string(), task_name: z.string(),
  task_digest: z.string(), contract_snapshot: z.record(z.string(), z.unknown()),
  contract_digest: z.string(), membership_digest: z.string(),
  coverage: z.array(z.record(z.string(), z.unknown())), presentation: humanReviewWireSchema,
  revisions: z.array(decisionWireSchema), machine_measures: z.array(z.record(z.string(), z.unknown())),
});

/** Convert the validated API presentation without deriving or sorting blind labels. */
export function humanReviewFromWire(wire: z.infer<typeof humanReviewWireSchema>) {
  return {
    groupId: wire.group_id, taskId: wire.task_id, state: wire.state,
    intendedCount: wire.intended_count, eligibleCount: wire.eligible_count,
    unavailableCount: wire.unavailable_count, coverage: wire.coverage,
    collectionId: wire.collection_id, roundNumber: wire.round_number,
    presentationId: wire.presentation_id, revision: wire.revision, revealed: wire.revealed,
    canReview: wire.can_review,
    candidates: wire.candidates.map((candidate) => ({ candidateId: candidate.candidate_id,
      label: candidate.label, taskId: candidate.task_id, version: candidate.version,
      notices: candidate.notices, identity: candidate.identity })),
    decision: wire.decision && { revision: wire.decision.revision, outcome: wire.decision.outcome,
      selectedCandidateIds: wire.decision.selected_candidate_ids, notes: wire.decision.notes,
      shownTaskIds: wire.decision.shown_task_ids, createdAt: wire.decision.created_at },
  };
}
export type HumanReview = ReturnType<typeof humanReviewFromWire>;
export type HumanReviewOutcome = z.infer<typeof outcomeSchema>;
export type HumanReviewExport = z.infer<typeof exportWireSchema>;
export type HumanReviewDocument = "original" | "revised" | "redline";
export interface HumanReviewSave {
  presentationId: string; expectedRevision: number; idempotencyKey: string; outcome: HumanReviewOutcome;
  selectedCandidateIds: string[]; notes: string; shownTaskIds: string[];
}

/** Scope personal projections to the signed-in identity; events invalidate the group prefix. */
export const humanReviewKeys = {
  /** Invalidate one identity's complete review projection for a group. */
  group: (userId: string, groupId: string) => ["human-review", userId, groupId] as const,
  /** Isolate a frozen task presentation. */
  task: (userId: string, groupId: string, taskId: string) => ["human-review", userId, groupId, taskId] as const,
  /** Key a run entry's read under its group, so the group's review events refresh a shown notice. */
  run: (userId: string, groupId: string, jobId: string) => ["human-review", userId, groupId, "run", jobId] as const,
  /** Key a trial's saved decisions outside any group prefix; a saved decision invalidates it. */
  trial: (userId: string, trialId: string) => ["human-review-trial", userId, trialId] as const,
  /** Key a frozen document outside the group prefix, so a review event never downloads it again. */
  document: (userId: string, ...frozen: unknown[]) => ["human-review-document", userId, ...frozen] as const,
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

/** Read the review of the task a run ran; its `groupId` names the routes the reader uses next. */
export async function fetchRunHumanReview(jobId: string, signal?: AbortSignal): Promise<HumanReview> {
  return humanReviewFromWire(humanReviewWireSchema.parse(await request(`/runs/${encodeURIComponent(jobId)}/human-review`, { signal })));
}

const trialDecisionsWireSchema = z.object({
  trial_id: z.string().uuid(), job_id: z.string().uuid().nullable(),
  human_preference: humanPreferenceWireSchema.nullable(),
  decisions: z.array(z.object({
    reviewer_id: z.string(), round_number: z.number().int().positive(), label: z.string(),
    outcome: outcomeSchema, chosen: z.boolean(), saved_at: z.string(),
  })),
});
export type TrialHumanReview = z.infer<typeof trialDecisionsWireSchema>;

/** Read every reviewer's saved decision on rounds that showed one trial's output. */
export async function fetchTrialHumanReview(trialId: string, signal?: AbortSignal): Promise<TrialHumanReview> {
  return trialDecisionsWireSchema.parse(await request(`/trials/${encodeURIComponent(trialId)}/human-review`, { signal }));
}

/** Refetch every read that counts saved decisions: run lists, task trial lists, trial pages. */
export function invalidatePreferenceReads(client: QueryClient): Promise<void> {
  const runs = runKeys.list("", {})[0];
  // Trial summaries cache a run's evidence, which counts no decision.
  const summaries = new Set<unknown>([runKeys.trialSummary("", "")[1], runKeys.trialSummaries("", [])[1]]);
  const trial = humanReviewKeys.trial("", "")[0];
  const [taskRoot, , , taskRuns] = queryKeys.taskRuns("", "");
  return client.invalidateQueries({ predicate: ({ queryKey }) => (queryKey[0] === runs && !summaries.has(queryKey[1]))
    || queryKey[0] === trial || (queryKey[0] === taskRoot && queryKey[3] === taskRuns) });
}

/** Read a reviewer's existing presentation and saved decision. */
export async function fetchHumanReview(groupId: string, taskId: string, signal?: AbortSignal): Promise<HumanReview> {
  return humanReviewFromWire(humanReviewWireSchema.parse(await request(taskPath(groupId, taskId), { signal })));
}

/** Open a prepared comparison, reusing the reviewer's frozen randomized presentation. */
export async function openHumanReview(groupId: string, taskId: string): Promise<HumanReview> {
  return humanReviewFromWire(humanReviewWireSchema.parse(await request(`${taskPath(groupId, taskId)}/open`, { method: "POST" })));
}

/** Save an authenticated categorical decision against the displayed revision. */
export async function saveHumanReview(groupId: string, taskId: string, input: HumanReviewSave): Promise<HumanReview> {
  const payload = await request(`${taskPath(groupId, taskId)}/decision`, { method: "PUT", body: JSON.stringify({
    presentation_id: input.presentationId, expected_revision: input.expectedRevision, idempotency_key: input.idempotencyKey,
    outcome: input.outcome, selected_candidate_ids: input.selectedCandidateIds, notes: input.notes,
    shown_task_ids: input.shownTaskIds,
  }) });
  return humanReviewFromWire(humanReviewWireSchema.parse(payload));
}

/** Fetch one complete sanitized display only when its reader tab is selected. */
export async function fetchHumanReviewDocument(groupId: string, taskId: string, candidateId: string, document: HumanReviewDocument, signal?: AbortSignal): Promise<string> {
  const response = await fetch(`${API_BASE_URL}${taskPath(groupId, taskId)}/candidates/${encodeURIComponent(candidateId)}/documents/${document}`, { signal, cache: "no-store" });
  if (response.ok) return response.text();
  const payload: unknown = await response.json().catch(() => null);
  throw new ApiRequestError(requestErrorDetail(payload, response.status, "Human review"), response.status);
}

/** Read identity evidence only after the server has accepted a decision, including skip. */
/** Reveal or export the caller's saved review; `collectionId` names the round the reader holds, else the newest. */
export async function fetchHumanReviewEvidence(groupId: string, taskId: string, kind: "reveal" | "export", collectionId?: string | null, signal?: AbortSignal): Promise<HumanReviewExport> {
  const round = collectionId ? `?collection_id=${encodeURIComponent(collectionId)}` : "";
  return exportWireSchema.parse(await request(`${taskPath(groupId, taskId)}/${kind}${round}`, { signal }));
}

/** Fetch candidate explanations and provenance only after a recorded decision. */
export async function fetchHumanReviewCandidateEvidence(groupId: string, taskId: string, candidateId: string, signal?: AbortSignal) {
  const payload = await request(`${taskPath(groupId, taskId)}/candidates/${encodeURIComponent(candidateId)}/evidence`, { signal });
  return z.object({ changes: z.unknown(), provenance: z.unknown(), completion: z.unknown() }).parse(payload);
}

