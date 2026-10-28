import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

export interface CommentTarget {
  artifact_name: string;
  archive_name?: string;
  artifact_sha256: string;
}

const commentSchema = z.object({
  id: z.string(), trial_id: z.string(), artifact_name: z.string(),
  archive_name: z.string().nullable(), artifact_sha256: z.string(),
  change_id: z.string().nullable(), user_id: z.string(), author: z.string(),
  body: z.string(), created_at: z.string(),
});
export type OutputComment = z.infer<typeof commentSchema>;

/** Load comments only for the requested immutable retained artifact. */
export async function fetchOutputComments(trialId: string, target: CommentTarget): Promise<OutputComment[]> {
  const query = new URLSearchParams({ artifact_name: target.artifact_name, artifact_sha256: target.artifact_sha256 });
  if (target.archive_name) query.set("archive_name", target.archive_name);
  const response = await fetch(`${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/output-comments?${query}`);
  if (!response.ok) throw new Error(`Comments request failed with HTTP ${response.status}`);
  return z.array(commentSchema).parse(await response.json());
}

/** Persist a comment through the authenticated trial evidence API. */
export async function createOutputComment(trialId: string, target: CommentTarget, body: string, changeId: string | null): Promise<OutputComment> {
  const response = await fetch(`${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/output-comments`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...target, body, change_id: changeId }),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    throw new Error(typeof payload?.detail === "string" ? payload.detail : `Comment save failed with HTTP ${response.status}`);
  }
  return commentSchema.parse(await response.json());
}
