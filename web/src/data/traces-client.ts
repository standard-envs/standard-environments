import { queryOptions } from "@tanstack/react-query";
import { z } from "zod";

import type { AtifTrajectory } from "@/contracts/atif";

import { datasetJson } from "./dataset-client";
import { createDisplayAssembler } from "./prepared-display";

export const traceStatusSchema = z.enum(["uploaded", "converting", "ready", "failed"]);
export type TraceStatus = z.infer<typeof traceStatusSchema>;

const folderSchema = z.object({
  folder_id: z.string(),
  owner_id: z.string(),
  name: z.string(),
  created_at: z.string(),
});
const groupSchema = z.object({
  group_id: z.string(),
  folder_id: z.string(),
  label: z.string(),
  source: z.string(),
  status: traceStatusSchema,
  failure: z.string().nullable(),
  uploaded_at: z.string(),
  byte_count: z.number().int().nonnegative(),
  lane_count: z.number().int().nonnegative(),
});

/** One agent's transcript in a group, with the subagents it started nested under it. */
export interface TraceLane {
  lane_id: string;
  group_id: string;
  parent_lane_id: string | null;
  agent_id: string | null;
  harness: string;
  event_count: number;
  started_at: string | null;
  ended_at: string | null;
  depth: number;
  children: TraceLane[];
}

const laneFieldsSchema = z.object({
  lane_id: z.string(),
  group_id: z.string(),
  parent_lane_id: z.string().nullable(),
  agent_id: z.string().nullable(),
  harness: z.string(),
  event_count: z.number().int().nonnegative(),
  started_at: z.string().nullable(),
  ended_at: z.string().nullable(),
  depth: z.number().int().nonnegative(),
  children: z.array(z.unknown()),
});
const folderDetailSchema = folderSchema.extend({ groups: z.array(groupSchema) });
const groupDetailWireSchema = groupSchema.extend({ lanes: z.array(z.unknown()) });

/** Validate a lane tree one node at a time from a queue: a recursive schema overflows the stack
 *  near 1,000 levels, and the API serves chains of any depth (`test_trace_lane_tree.py`). */
function parseLaneTree(roots: unknown[]): TraceLane[] {
  const lanes: TraceLane[] = [];
  const queue = roots.map((node) => ({ node, siblings: lanes }));
  for (let index = 0; index < queue.length; index += 1) {
    const { node, siblings } = queue[index];
    const { children, ...fields } = laneFieldsSchema.parse(node);
    const lane: TraceLane = { ...fields, children: [] };
    siblings.push(lane);
    for (const child of children) queue.push({ node: child, siblings: lane.children });
  }
  return lanes;
}
const laneDisplaySchema = z.object({
  metadata: z.record(z.string(), z.unknown()),
  chunks: z.array(z.object({
    chunk_index: z.number().int().nonnegative(),
    step_index: z.number().int().nonnegative(),
    part_index: z.number().int().nonnegative(),
    part_count: z.number().int().positive(),
    content: z.string(),
  })),
  total_bytes: z.number().int().nonnegative(),
});

export type TraceFolder = z.infer<typeof folderSchema>;
export type TraceGroup = z.infer<typeof groupSchema>;
export type TraceFolderDetail = z.infer<typeof folderDetailSchema>;
export type TraceGroupDetail = TraceGroup & { lanes: TraceLane[] };

/** Query keys for the caller's trace folders, one folder, one group and one lane's playback. */
export const traceKeys = {
  folders: (userId: string) => ["trace-folders", userId] as const,
  folder: (userId: string, folderId: string) => ["trace-folder", userId, folderId] as const,
  group: (userId: string, groupId: string) => ["trace-groups", userId, groupId] as const,
  lane: (userId: string, laneId: string) => ["trace-lanes", userId, laneId] as const,
};

/** The caller's own and shared trace folders, newest first. */
export async function fetchTraceFolders(signal?: AbortSignal): Promise<TraceFolder[]> {
  return z.array(folderSchema).parse(await datasetJson("/trace-folders", signal));
}

/** One folder with its uploaded groups. */
export async function fetchTraceFolder(folderId: string, signal?: AbortSignal): Promise<TraceFolderDetail> {
  return folderDetailSchema.parse(await datasetJson(`/trace-folders/${encodeURIComponent(folderId)}`, signal));
}

/** One group with its lane tree, the lead first. */
export async function fetchTraceGroup(groupId: string, signal?: AbortSignal): Promise<TraceGroupDetail> {
  const { lanes, ...group } = groupDetailWireSchema.parse(await datasetJson(`/trace-groups/${encodeURIComponent(groupId)}`, signal));
  return { ...group, lanes: parseLaneTree(lanes) };
}

/** One converted lane as the trajectory the viewer plays, decoded by the trial display's assembler. */
export async function fetchTraceLaneTrajectory(laneId: string, signal?: AbortSignal): Promise<AtifTrajectory> {
  const wire = laneDisplaySchema.parse(await datasetJson(`/trace-lanes/${encodeURIComponent(laneId)}/display`, signal));
  const display = {
    state: "ready" as const, revision: laneId, metadata: wire.metadata,
    chunk_count: wire.chunks.length, total_bytes: wire.total_bytes, reason: null,
  };
  const trajectory = createDisplayAssembler(display)([{ state: "ready", revision: laneId, chunks: wire.chunks, next_offset: null }]);
  if (!trajectory) throw new Error("Invalid trace lane display.");
  return trajectory;
}

/** The lane playback query; a converted lane never changes, so it is read once. */
export function traceLaneQuery(userId: string, laneId: string) {
  return queryOptions({
    queryKey: traceKeys.lane(userId, laneId),
    queryFn: ({ signal }) => fetchTraceLaneTrajectory(laneId, signal),
    staleTime: Infinity,
  });
}
