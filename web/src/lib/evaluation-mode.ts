import { z } from "zod";

export const evaluationModeSchema = z.enum(["scored", "human_preference"]);
export const reviewStatusSchema = z.enum(["pending", "ready", "invalid", "unavailable", "failed"]);
export type EvaluationMode = z.infer<typeof evaluationModeSchema>;
export type ReviewStatus = z.infer<typeof reviewStatusSchema>;

const REVIEW_LABELS: Record<ReviewStatus, string> = {
  pending: "Preparing for human review",
  ready: "Ready for human review",
  invalid: "Output integrity failed",
  unavailable: "Output integrity unavailable",
  failed: "Attempt failed",
};

/** Readiness comes from retained technical integrity, never from a finished job alone. */
export function humanReviewLabel(status?: ReviewStatus | null): string {
  return status ? REVIEW_LABELS[status] : "Human review";
}
