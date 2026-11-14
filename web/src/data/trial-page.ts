import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { fetchGrade, fetchTranscript, fetchTrialLinks, jobFromWire, trialDetailFromWire } from "./client";
import { queryKeys } from "./hooks";
import { humanReviewKeys, trialHumanReviewFromWire } from "./human-reviews-client";
import { checkedChunkPage, displaySchema, preparedChunksQuery, preparedDisplayQuery, ROOT_TRAJECTORY, type DisplayChunkPage } from "./prepared-display";
import { trialDetailQuery } from "./trial-detail-query";
import {
  fetchTrialRetryState,
  fetchTrialVerifier,
  gradingsFromWire,
  tracesFromWire,
  trialAnalysisFromWire,
  type PartAnswer,
} from "./trial-stream";

const answerSchema = z.object({ status: z.number().int(), body: z.unknown() });
const trialPageSchema = z.object({ trial_id: z.string(), parts: z.record(z.string(), answerSchema) });

/** Every route answer the trial page shows on load, read once (`GET /trials/{id}/page`). */
export async function fetchTrialPage(trialId: string, signal?: AbortSignal): Promise<Record<string, PartAnswer>> {
  const response = await fetch(`${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/page`, { cache: "no-store", signal });
  if (!response.ok) throw new Error(`Trial page read failed (${response.status}).`);
  return trialPageSchema.parse(await response.json()).parts as Record<string, PartAnswer>;
}

/** Read the page once and hand each panel its own route's answer under that panel's key;
 *  a panel whose answer is absent or refused reads its route itself. */
export function trialPageQuery(client: QueryClient, trialId: string, userId: string) {
  return queryOptions({
    queryKey: ["trial-page", trialId, userId] as const,
    queryFn: async ({ signal }) => {
      await seedTrialPage(client, trialId, userId, await fetchTrialPage(trialId, signal));
      return true;
    },
    // The panels' own keys hold the data; this entry only marks the read as done.
    staleTime: 30_000,
    gcTime: 30_000,
    retry: false,
  });
}

/** Store each carried answer the way that panel's own read would have stored it. */
export async function seedTrialPage(client: QueryClient, trialId: string, userId: string, parts: Record<string, PartAnswer>) {
  /** The named part when its status is one a panel reads as an answer. */
  const answer = (name: string, ...statuses: number[]) => {
    const part = parts[name];
    return part && statuses.includes(part.status) ? part : undefined;
  };
  /** A part's body, or `null` for a 404, as the panel's own fetcher returns it. */
  const found = (part: PartAnswer) => (part.status === 404 ? null : part.body);
  const detailAnswer = answer("detail", 200);
  if (!detailAnswer) return;
  const detail = trialDetailFromWire(detailAnswer.body);
  client.setQueryData(trialDetailQuery(trialId, userId).queryKey, detail);
  client.setQueryData(queryKeys.trialTask(trialId, userId), await fetchTrialLinks(trialId, userId, detail));
  client.setQueryData(queryKeys.transcript(trialId, userId), await fetchTranscript(trialId, userId, detail));
  client.setQueryData(queryKeys.grade(trialId, userId), await fetchGrade(trialId, userId, detail));
  client.setQueryData(["trial", trialId, "grading-retry", userId], await fetchTrialRetryState(trialId, detail));
  const rewards = answer("rewards", 200, 404);
  const gradingDetails = answer("grading_details", 200, 404);
  if (rewards && gradingDetails) {
    client.setQueryData(["trial", trialId, "verifier", userId], await fetchTrialVerifier(
      trialId, true, detail, { rewards, gradingDetails, ...(parts.task_toml ? { taskToml: parts.task_toml } : {}) },
    ));
  }
  const artifacts = answer("artifacts", 200, 404);
  if (artifacts) client.setQueryData(["trial", trialId, "traces", userId], tracesFromWire(found(artifacts)));
  const gradings = answer("gradings", 200, 404);
  if (gradings) client.setQueryData(["trial", trialId, "gradings", userId], gradingsFromWire(found(gradings)));
  const analysis = answer("analysis", 200, 404);
  if (analysis) {
    client.setQueryData(["trial", trialId, "analysis", userId], analysis.status === 404 ? null : trialAnalysisFromWire(analysis.body));
  }
  const review = answer("human_review", 200);
  if (review) client.setQueryData(humanReviewKeys.trial(userId, trialId), trialHumanReviewFromWire(review.body));
  const job = answer("job", 200);
  if (job && detail.job_id) client.setQueryData(queryKeys.job(detail.job_id, userId), jobFromWire(job.body));
  const display = answer("display", 200);
  if (!display) return;
  const metadata = displaySchema.parse(display.body);
  client.setQueryData(preparedDisplayQuery(trialId, userId, ROOT_TRAJECTORY).queryKey, metadata);
  // The carried pages run from the first until one completes a step, as the viewer reads them.
  const chunks = answer("chunks", 200);
  const revision = metadata.revision;
  if (!chunks || !revision || !Array.isArray(chunks.body) || chunks.body.length === 0) return;
  const chunkKey = preparedChunksQuery(trialId, userId, ROOT_TRAJECTORY, revision).queryKey;
  // A revision's pages never change, so pages the viewer already loaded are kept.
  if (client.getQueryData(chunkKey)) return;
  const pageParams: number[] = [];
  const pages: DisplayChunkPage[] = [];
  try {
    for (const body of chunks.body) {
      const offset = pages.at(-1)?.next_offset ?? 0;
      pages.push(checkedChunkPage(body, revision, offset));
      pageParams.push(offset);
    }
  } catch {
    // A page that fails its checks is left to the viewer's own read, which reports it.
    return;
  }
  client.setQueryData(chunkKey, { pages, pageParams });
}
