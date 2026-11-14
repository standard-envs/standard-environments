import { infiniteQueryOptions, queryOptions, type QueryClient } from "@tanstack/react-query";
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import type { AtifStep, AtifTrajectory } from "@/contracts/atif";
import { parseRecordedStepText, parseRecordedTrajectoryText } from "./trial-stream";

const stateSchema = z.enum(["pending", "ready", "unavailable", "failed"]);
export const displaySchema = z.object({
  state: stateSchema,
  revision: z.string().nullable(),
  metadata: z.record(z.string(), z.unknown()).nullable(),
  chunk_count: z.number().int().nonnegative(),
  total_bytes: z.number().int().nonnegative(),
  reason: z.string().nullable(),
});
const chunkSchema = z.object({
  chunk_index: z.number().int().nonnegative(),
  step_index: z.number().int().nonnegative(),
  part_index: z.number().int().nonnegative(),
  part_count: z.number().int().positive(),
  content: z.string(),
});
const pageSchema = z.object({
  state: stateSchema,
  revision: z.string().nullable(),
  chunks: z.array(chunkSchema),
  next_offset: z.number().int().nonnegative().nullable(),
});
export type PreparedDisplay = z.infer<typeof displaySchema>;
export type DisplayChunkPage = z.infer<typeof pageSchema>;
export const ROOT_TRAJECTORY = "agent/trajectory.json";
const CACHE_BYTES = 16 * 1024 * 1024;
const CACHE_ENTRIES = 32;

/** Preserve denial status so a cached timeline cannot survive an authorization failure. */
export class PreparedDisplayReadError extends Error {
  /** Keep the server's status alongside the panel's readable failure. */
  constructor(readonly status: number) { super(status === 404 ? "This transcript is no longer available." : `Trajectory read failed (${status}).`); }
}

/** Distinguish an older server from an authorized missing trajectory. */
export class PreparedDisplayUnsupported extends Error {}

/** Request one bounded display response through the authenticated API transport. */
async function readDisplay(path: string, signal?: AbortSignal): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, { cache: "no-store", signal });
  if (response.status === 404) throw new PreparedDisplayUnsupported("Prepared display is unavailable.");
  if (!response.ok) throw new PreparedDisplayReadError(response.status);
  return response.json();
}

/** Share the metadata read between intent prefetch and the actual viewer. */
export function preparedDisplayQuery(trialId: string, userId: string, artifactPath = ROOT_TRAJECTORY) {
  return queryOptions({
    queryKey: ["prepared-display", userId, trialId, artifactPath, "metadata"] as const,
    queryFn: async ({ signal }) => displaySchema.parse(await readDisplay(
      `/trials/${encodeURIComponent(trialId)}/display?artifact_path=${encodeURIComponent(artifactPath)}`, signal,
    )),
    staleTime: 30_000,
    gcTime: 5 * 60_000,
    retry: false,
  });
}

/** Explicitly restart a failed durable preparation request without turning waiting into retries. */
export async function retryPreparedDisplay(trialId: string, artifactPath = ROOT_TRAJECTORY): Promise<PreparedDisplay> {
  const response = await fetch(`${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/display/retry?artifact_path=${encodeURIComponent(artifactPath)}`, { method: "POST", cache: "no-store" });
  if (!response.ok) throw new Error(`Trajectory preparation retry failed (${response.status}).`);
  return displaySchema.parse(await response.json());
}

/** Validate one chunk page against its revision, offset, order and fragment size. */
export function checkedChunkPage(payload: unknown, revision: string, offset: number): DisplayChunkPage {
  const page = pageSchema.parse(payload);
  if (page.state !== "ready" || page.revision !== revision) throw new Error("Trajectory revision changed. Refresh the transcript to continue.");
  for (let index = 0; index < page.chunks.length; index += 1) {
    const chunk = page.chunks[index]!;
    if (chunk.chunk_index !== offset + index || new TextEncoder().encode(chunk.content).byteLength > 128 * 1024) {
      throw new Error("Invalid trajectory chunk order or size.");
    }
  }
  if (page.next_offset !== null && (page.next_offset <= offset || page.next_offset !== offset + page.chunks.length)) throw new Error("Invalid trajectory chunk cursor.");
  return page;
}

/** Keep every cached body tied to both the authorized identity and immutable revision. */
export function preparedChunksQuery(trialId: string, userId: string, artifactPath: string, revision: string) {
  return infiniteQueryOptions({
    queryKey: ["prepared-display", userId, trialId, artifactPath, revision, "chunks"] as const,
    initialPageParam: 0,
    queryFn: async ({ pageParam, signal }) => checkedChunkPage(await readDisplay(
      `/trials/${encodeURIComponent(trialId)}/display/chunks?artifact_path=${encodeURIComponent(artifactPath)}&revision=${encodeURIComponent(revision)}&offset=${pageParam}&limit=8`, signal,
    ), revision, pageParam),
    getNextPageParam: (page) => page.next_offset ?? undefined,
    staleTime: Infinity,
    gcTime: 5 * 60_000,
    retry: false,
  });
}

/** Cache completed step decoding across appended pages of one immutable revision. */
export function createDisplayAssembler(display: PreparedDisplay | undefined) {
  let previousPages: readonly DisplayChunkPage[] = [];
  let previousSteps: AtifStep[] = [];
  let previousParts: string[] = [];
  let previousChunkIndex = 0;
  let previousPartCount = 0;
  /** Decode new fragments once and leave the incomplete trailing step out of the visible timeline. */
  return (pages: readonly DisplayChunkPage[]): AtifTrajectory | null => {
    if (display?.state !== "ready" || !display.metadata) return null;
    const appended = previousPages.length <= pages.length && previousPages.every((page, index) => page === pages[index]);
    const steps = appended ? [...previousSteps] : [];
    let parts = appended ? [...previousParts] : [];
    let chunkIndex = appended ? previousChunkIndex : 0;
    let partCount = appended ? previousPartCount : 0;
    for (const page of pages.slice(appended ? previousPages.length : 0)) {
      for (const chunk of page.chunks) {
        if (chunk.chunk_index !== chunkIndex++ || chunk.step_index !== steps.length || chunk.part_index !== parts.length) throw new Error("Invalid trajectory step order.");
        if (parts.length === 0) partCount = chunk.part_count;
        if (partCount !== chunk.part_count || chunk.part_index >= partCount) throw new Error("Invalid trajectory fragment count.");
        parts.push(chunk.content);
        if (parts.length === partCount) {
          const step = parseRecordedStepText(parts.join(""));
          if (steps.length && step.step_id <= steps[steps.length - 1]!.step_id) throw new Error("Invalid ATIF step order.");
          steps.push(step);
          parts = [];
        }
      }
    }
    const { step_count: stepCount, ...metadata } = display.metadata;
    if (pages.length && pages[pages.length - 1]!.next_offset === null &&
        (parts.length || chunkIndex !== display.chunk_count || typeof stepCount === "number" && steps.length !== stepCount)) throw new Error("Incomplete prepared trajectory.");
    const header = parseRecordedTrajectoryText(JSON.stringify({ ...metadata, steps: [] }));
    if (!header) throw new Error("Invalid prepared trajectory metadata.");
    previousPages = pages;
    previousSteps = steps;
    previousParts = parts;
    previousChunkIndex = chunkIndex;
    previousPartCount = partCount;
    return { ...header, steps };
  };
}

const assemblers = new WeakMap<DisplayChunkPage, { display: PreparedDisplay; assemble: ReturnType<typeof createDisplayAssembler> }>();

/** Reconstruct a requested prepared page sequence, preserving all original ATIF fields. */
export function trajectoryFromDisplay(display: PreparedDisplay, pages: readonly DisplayChunkPage[]): AtifTrajectory | null {
  const first = pages[0];
  if (!first) return createDisplayAssembler(display)(pages);
  let cached = assemblers.get(first);
  if (!cached || cached.display !== display) {
    cached = { display, assemble: createDisplayAssembler(display) };
    assemblers.set(first, cached);
  }
  return cached.assemble(pages);
}

/** Bound retained inactive bodies while leaving an open reader's evidence intact. */
export function trimPreparedDisplayCache(client: QueryClient, userId: string): void {
  const queries = client.getQueryCache().findAll({ queryKey: ["prepared-display"] });
  let bytes = 0;
  let entries = 0;
  for (const query of [...queries].sort((a, b) => b.state.dataUpdatedAt - a.state.dataUpdatedAt)) {
    if (query.queryKey[1] !== userId) {
      client.removeQueries({ queryKey: query.queryKey, exact: true });
      continue;
    }
    const data = query.state.data as { pages?: DisplayChunkPage[] } | undefined;
    const size = data?.pages?.reduce((total, page) => total + page.chunks.reduce((sum, chunk) => sum + new TextEncoder().encode(chunk.content).byteLength, 0), 0) ?? 0;
    bytes += size;
    entries += 1;
    if (!query.isActive() && (bytes > CACHE_BYTES || entries > CACHE_ENTRIES)) client.removeQueries({ queryKey: query.queryKey, exact: true });
  }
}
