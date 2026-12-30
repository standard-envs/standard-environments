import { queryOptions } from "@tanstack/react-query";
import { z } from "zod";

import type { AtifTrajectory } from "@/contracts/atif";
import { API_BASE_URL } from "@/lib/api-base";
import { isSecretFileName, redactSecrets } from "@/lib/credential-patterns.mjs";

import { datasetJson, DatasetRequestError, errorDetail } from "./dataset-client";
import { createDisplayAssembler } from "./prepared-display";

export const traceStatusSchema = z.enum(["uploaded", "converting", "ready", "failed"]);
export type TraceStatus = z.infer<typeof traceStatusSchema>;

const folderSchema = z.object({
  folder_id: z.string(),
  owner_id: z.string(),
  name: z.string(),
  created_at: z.string(),
});
const folderShareSchema = z.object({
  user_id: z.string(),
  email: z.string().nullable(),
  display_name: z.string().nullable(),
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
const linkedRepositorySchema = z.object({
  full_name: z.string(),
  // Empty for the whole repository.
  folder: z.string(),
  linked_at: z.string(),
  // The owner's own connection; null for anyone the workflow is shared with.
  source_id: z.string().nullable(),
});

// Keep permitted lane names such as __proto__ as data in the map.
const laneRepositoriesSchema = z
  .custom<Record<string, unknown>>((value) => value !== null && typeof value === "object" && !Array.isArray(value))
  .transform((value) => Object.entries(value))
  .pipe(z.array(z.tuple([z.string(), linkedRepositorySchema])))
  .transform((entries) => new Map(entries));

const refinementLinksSchema = z.object({
  repository: linkedRepositorySchema.nullable(),
  lane_repositories: laneRepositoriesSchema.optional(),
});

const folderDetailSchema = folderSchema.extend({
  groups: z.array(groupSchema),
  // Null, or absent from an older API, where refinement is not set up; then nothing shows.
  refinement: refinementLinksSchema.nullish(),
  // App-owned repository links, also populated before refinement is switched on (ADR-0110).
  repository_links: refinementLinksSchema.nullish(),
});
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
export type TraceFolderShare = z.infer<typeof folderShareSchema>;
export type TraceGroup = z.infer<typeof groupSchema>;
export type LinkedRepository = z.infer<typeof linkedRepositorySchema>;
export type TraceFolderDetail = z.infer<typeof folderDetailSchema>;
export type TraceGroupDetail = TraceGroup & { lanes: TraceLane[] };

/** The app-owned repository links of *folder*, whether refinement is switched on or not. */
export function workflowLinks(
  folder: Pick<TraceFolderDetail, "refinement" | "repository_links">,
): TraceFolderDetail["refinement"] {
  return folder.repository_links ?? folder.refinement ?? null;
}

/** The exact lane override takes precedence over the workflow repository. */
export function repositoryForLane(refinement: TraceFolderDetail["refinement"], lane: string): LinkedRepository | null {
  return refinement?.lane_repositories?.get(lane) ?? refinement?.repository ?? null;
}

/** Query keys for the caller's trace folders, one folder, one group and one lane's playback. */
export const traceKeys = {
  folders: (userId: string) => ["trace-folders", userId] as const,
  folder: (userId: string, folderId: string) => ["trace-folder", userId, folderId] as const,
  shares: (userId: string, folderId: string) => ["trace-folder-shares", userId, folderId] as const,
  group: (userId: string, groupId: string) => ["trace-groups", userId, groupId] as const,
  lane: (userId: string, laneId: string) => ["trace-lanes", userId, laneId] as const,
};

/** The caller's own and shared trace folders, newest first. */
export async function fetchTraceFolders(signal?: AbortSignal): Promise<TraceFolder[]> {
  return z.array(folderSchema).parse(await datasetJson("/trace-folders", signal));
}

/** Create a private workflow trace folder owned by the caller. */
export async function createTraceFolder(name: string): Promise<TraceFolder> {
  return folderSchema.parse(await datasetJson("/trace-folders", undefined, false, "POST", { name }));
}

/** One folder with its uploaded groups. */
export async function fetchTraceFolder(folderId: string, signal?: AbortSignal): Promise<TraceFolderDetail> {
  return folderDetailSchema.parse(await datasetJson(`/trace-folders/${encodeURIComponent(folderId)}`, signal));
}

/** Rename a workflow the caller owns and return the stored folder. */
export async function renameTraceFolder(folderId: string, name: string): Promise<TraceFolder> {
  return folderSchema.parse(
    await datasetJson(
      `/trace-folders/${encodeURIComponent(folderId)}`,
      undefined,
      false,
      "PATCH",
      { name },
    ),
  );
}

/** Everything kept of a workflow the caller owns, as one zip. */
export async function fetchWorkflowArchive(folderId: string): Promise<Blob> {
  return fetchZip(`${API_BASE_URL}/workflows/${encodeURIComponent(folderId)}/archive`);
}

/** The zip at *path*. It is held in memory until it is whole, so that one that broke off is never saved. */
export async function fetchZip(path: string): Promise<Blob> {
  const broke = () => {
    throw new Error("The download broke off. Try again.");
  };
  const response = await fetch(path, { cache: "no-store" }).catch(broke);
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => null);
    const { status } = response;
    throw new DatasetRequestError(
      errorDetail(payload, status, `The download failed with HTTP ${status}.`),
      status,
    );
  }
  return response.blob().catch(broke);
}

/** Delete a workflow the caller owns; its runs and saved traces go with it. */
export async function deleteTraceFolder(folderId: string): Promise<void> {
  await datasetJson(
    `/trace-folders/${encodeURIComponent(folderId)}`,
    undefined,
    true,
    "DELETE",
  );
}

/** Read the accounts a workflow is shared with, for its owner. */
export async function fetchTraceFolderShares(
  folderId: string,
  signal?: AbortSignal,
): Promise<TraceFolderShare[]> {
  return z
    .array(folderShareSchema)
    .parse(
      await datasetJson(
        `/trace-folders/${encodeURIComponent(folderId)}/shares`,
        signal,
      ),
    );
}

/** Share a workflow with one active account by its exact email. */
export async function shareTraceFolder(folderId: string, email: string): Promise<void> {
  await datasetJson(
    `/trace-folders/${encodeURIComponent(folderId)}/shares`,
    undefined,
    true,
    "POST",
    { email },
  );
}

/** Withdraw one account's read access to a workflow. */
export async function unshareTraceFolder(folderId: string, userId: string): Promise<void> {
  await datasetJson(
    `/trace-folders/${encodeURIComponent(folderId)}/shares/${encodeURIComponent(userId)}`,
    undefined,
    true,
    "DELETE",
  );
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

/** One local trace file picked or dropped by the caller, with its relative POSIX path. */
export interface PickedTraceFile {
  readonly path: string;
  readonly file: Blob;
}

/** Progress stage emitted while hashing, sending, and finalizing a trace upload. */
export type TraceUploadProgress =
  | { readonly phase: "hashing" }
  | { readonly phase: "uploading"; readonly completed: number; readonly total: number }
  | { readonly phase: "finalizing" };

/** Inputs for uploading one trace group through the STA-281 `/uploads` session API. */
export interface UploadTraceGroupInput {
  readonly folder?: string;
  readonly folderId?: string;
  readonly label?: string;
  readonly files: readonly PickedTraceFile[];
  readonly onProgress?: (progress: TraceUploadProgress) => void;
  readonly signal?: AbortSignal;
}

const uploadSessionSchema = z.object({
  session_id: z.string(),
  expires_at: z.string(),
  file_count: z.number().int().positive(),
  needed_count: z.number().int().nonnegative(),
  needed_bytes: z.number().int().nonnegative(),
});

const uploadTargetSchema = z.object({
  ordinal: z.number().int().nonnegative(),
  path: z.string(),
  size: z.number().int().nonnegative(),
  protocol: z.enum(["signed-put", "put"]),
  url: z.string(),
});

const uploadTargetPageSchema = z.object({
  items: z.array(uploadTargetSchema),
  next_start: z.number().int().nonnegative().nullable(),
});

type UploadTarget = z.infer<typeof uploadTargetSchema>;

/** Mirrors `_TARGET_FRESH_SECONDS` in `cli/src/ge_cli/_push.py`: refresh 15-min signed URLs after 10 min. */
const SIGNED_TARGET_FRESH_MS = 600_000;
// Matches ge_cli_core.trace_layout.MAX_CODEX_META_LINE_BYTES (2026-12-04, PR #3446).
const MAX_CODEX_META_LINE_BYTES = 1024 * 1024;
// 2026-12-05 (PR #3548 CodeRabbit review): a stalled cleanup DELETE held the drop zone busy and hid finalize errors.
const CANCEL_TIMEOUT_MS = 5_000;
// Review note (PR 3548), finding shown invalid: web/scripts/rest-inventory.mjs only attributes
// routes from literal `${API_BASE_URL}/uploads...` templates (rest-inventory.md), so extracting a
// shared path builder helper would drop all 5 `/uploads` operations from web/rest-inventory.json.
const API_PUT_PATH = /^\/uploads\/([^/]+)\/files\/(\d+)$/;

/** Throw when a single JSONL line carries a bare Codex or Cursor harness signature. */
function checkBareJsonlLine(line: string): void {
  if (!line) return;
  let parsed: unknown;
  try {
    parsed = JSON.parse(line);
  } catch {
    return;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return;
  const record = parsed as Record<string, unknown>;
  if (record.type === "session_meta") {
    throw new Error("Choose or drop the Codex sessions folder (sessions/<YYYY>/<MM>/<DD>/...) so it is not uploaded as Claude Code.");
  }
  if ("role" in record && !("type" in record)) {
    throw new Error("Choose or drop the Cursor projects folder (projects/<project>/agent-transcripts/<id>/...) so it is not uploaded as Claude Code.");
  }
}

/** Stream-scan JSONL lines across *file* in bounded chunks, enforcing the per-line raw UTF-8 byte limit. */
async function scanBareJsonlForHarness(file: Blob): Promise<void> {
  const decoder = new TextDecoder("utf-8");
  let offset = 0;
  let carryParts: Uint8Array[] = [];
  let carryBytes = 0;
  let skipUntilNewline = false;

  const inspectLine = (tail: Uint8Array, rawTailBytes: number) => {
    const rawLineBytes = carryBytes + rawTailBytes;
    if (rawLineBytes > MAX_CODEX_META_LINE_BYTES) {
      carryParts = [];
      carryBytes = 0;
      return;
    }
    const merged = new Uint8Array(carryBytes + tail.byteLength);
    let pos = 0;
    for (const part of carryParts) {
      merged.set(part, pos);
      pos += part.byteLength;
    }
    merged.set(tail, pos);
    carryParts = [];
    carryBytes = 0;
    checkBareJsonlLine(decoder.decode(merged).trim());
  };

  while (offset < file.size) {
    const end = Math.min(offset + MAX_CODEX_META_LINE_BYTES, file.size);
    const chunk = new Uint8Array(await file.slice(offset, end).arrayBuffer());
    offset = end;
    let cursor = 0;
    while (cursor < chunk.byteLength) {
      const nl = chunk.indexOf(0x0a, cursor);
      if (nl < 0) {
        if (!skipUntilNewline) {
          const rest = chunk.subarray(cursor);
          if (carryBytes + rest.byteLength > MAX_CODEX_META_LINE_BYTES) {
            carryParts = [];
            carryBytes = 0;
            skipUntilNewline = true;
          } else {
            carryParts.push(rest);
            carryBytes += rest.byteLength;
          }
        }
        break;
      }
      if (skipUntilNewline) {
        skipUntilNewline = false;
        cursor = nl + 1;
        continue;
      }
      // Count raw UTF-8 bytes including '\n' (0x0a) before decoding or trimming.
      inspectLine(chunk.subarray(cursor, nl), nl - cursor + 1);
      cursor = nl + 1;
    }
  }
  if (!skipUntilNewline && carryBytes > 0) {
    inspectLine(new Uint8Array(0), 0);
  }
}

/** Guard a bare root file against silent Claude Code misclassification when its folder path is required. */
async function rejectBarePathDependentTrace(files: readonly PickedTraceFile[]): Promise<void> {
  if (files.length !== 1 || files[0]!.path.includes("/")) return;
  const { path, file } = files[0]!;
  if (path === "trajectory.json") {
    throw new Error("Choose or drop the trial folder containing trajectory.json so its trial name is preserved.");
  }
  if (path === "transcript.jsonl" || path === "transcript_full.jsonl") {
    throw new Error("Choose or drop the Antigravity brain folder so its conversation path is preserved.");
  }
  if (!path.endsWith(".jsonl")) return;
  await scanBareJsonlForHarness(file);
}

/** Parse an upload API JSON body, replacing raw zod dumps with a concise user-facing error. */
function parseUploadResponse<T>(schema: z.ZodType<T>, payload: unknown): T {
  const parsed = schema.safeParse(payload);
  if (!parsed.success) throw new Error("The upload server returned an unexpected response.");
  return parsed.data;
}

/** Extract an API error `detail` string, or a generic HTTP status message. */
function uploadErrorDetail(payload: unknown, status: number): string {
  if (payload && typeof payload === "object" && "detail" in payload) {
    const { detail } = payload as { detail: unknown };
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail) && detail.length > 0) {
      const first = detail[0];
      if (first && typeof first === "object" && "msg" in first && typeof first.msg === "string") {
        return first.msg;
      }
    }
  }
  return `Trace upload failed with HTTP ${status}`;
}

/** True when *paths* already begin at a canonical trace-group root for any supported harness. */
function isCanonicalTraceRoot(paths: readonly string[]): boolean {
  if (paths.length === 1) {
    const parts = paths[0]!.split("/");
    if (parts.length === 2 && parts[1] === "trajectory.json") return true;
  }
  const isCodex = paths.every((path) => {
    const parts = path.split("/");
    return parts.length === 5 && parts[0] === "sessions" && /^\d{4}$/.test(parts[1]!) && /^\d{2}$/.test(parts[2]!) && /^\d{2}$/.test(parts[3]!) && parts[4]!.endsWith(".jsonl") && parts[4]!.length > 6;
  });
  if (isCodex) return true;
  const isAntigravity = paths.every((path) => {
    const parts = path.split("/");
    return parts.length === 5 && parts[0] === "brain" && parts[2] === ".system_generated" && parts[3] === "logs" && (parts[4] === "transcript_full.jsonl" || parts[4] === "transcript.jsonl");
  });
  if (isAntigravity) return true;
  const isCursor = paths.length === 1 && (() => {
    const parts = paths[0]!.split("/");
    return parts.length === 5 && parts[0] === "projects" && parts[2] === "agent-transcripts" && parts[4]!.endsWith(".jsonl") && parts[4]!.length > 6;
  })();
  if (isCursor) return true;
  return paths.some((path) => {
    const parts = path.split("/");
    return (parts.length === 1 && path.endsWith(".jsonl") && path.length > 6) || (parts.length === 3 && parts[1] === "subagents" && parts[2]!.endsWith(".jsonl"));
  });
}

/** True when *path* is a Claude tool-results or subagent `.meta.json` sidecar under a present lead. */
function isClaudeSidecar(path: string, rootLeads: ReadonlySet<string>): boolean {
  const parts = path.split("/");
  if (parts.length < 3 || !rootLeads.has(parts[0]!)) return false;
  if (parts[1] === "tool-results") return true;
  return parts.length === 3 && parts[1] === "subagents" && parts[2]!.endsWith(".meta.json");
}

/** Clean dropped/picked paths, strip one outer wrapper folder, and drop Claude sidecars. */
export function normalizeTraceUploadFiles(picked: readonly PickedTraceFile[]): PickedTraceFile[] {
  const cleaned = picked
    .map(({ path, file }) => ({ path: path.replace(/^\/+/, ""), file }))
    .filter(({ path }) => path.length > 0 && path.split("/").at(-1) !== ".DS_Store");
  if (cleaned.length === 0) throw new Error("Choose at least one trace file to upload.");
  const paths = cleaned.map((item) => item.path);
  const firstSegment = paths[0]!.split("/")[0];
  const sharedWrapper = Boolean(firstSegment) && paths.every((path) => path.startsWith(`${firstSegment}/`) && path.length > firstSegment!.length + 1);
  let normalized = cleaned;
  if (sharedWrapper && !isCanonicalTraceRoot(paths)) {
    const inner = paths.map((path) => path.slice(firstSegment!.length + 1));
    if (isCanonicalTraceRoot(inner)) {
      normalized = cleaned.map((item, index) => ({ path: inner[index]!, file: item.file }));
    }
  }
  const rootLeads = new Set(
    normalized
      .filter(({ path }) => !path.includes("/") && path.endsWith(".jsonl") && path.length > 6)
      .map(({ path }) => path.slice(0, -6)),
  );
  return rootLeads.size === 0 ? normalized : normalized.filter(({ path }) => !isClaudeSidecar(path, rootLeads));
}

/** Refuse credential filenames or token-bearing paths before reading or uploading any bytes. */
function assertSafeTraceFilenames(
  raw: readonly PickedTraceFile[],
  normalized: readonly PickedTraceFile[],
): void {
  if (
    raw.some(({ path }) => isSecretFileName(path))
    || normalized.some(({ path }) => isSecretFileName(path) || redactSecrets(path) !== path)
  ) {
    throw new Error("Trace file names contain credential material; nothing uploaded.");
  }
}

/** Decode strict UTF-8 text (refusing binary/NUL bytes) and mask known shapes and sensitive keys. */
async function maskTraceFile(file: Blob): Promise<{ readonly bytes: Uint8Array; readonly blob: Blob }> {
  const rawBytes = new Uint8Array(await file.arrayBuffer());
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(rawBytes);
  } catch {
    throw new Error("Trace files must be UTF-8 text without binary data; nothing uploaded.");
  }
  if (text.includes("\0")) {
    throw new Error("Trace files must be UTF-8 text without binary data; nothing uploaded.");
  }
  const maskedBytes = new TextEncoder().encode(redactSecrets(text));
  return { bytes: maskedBytes, blob: new Blob([maskedBytes], { type: "application/octet-stream" }) };
}

/** Compute `sha256:<64 hex>` for *bytes* using Web Crypto. */
async function sha256Digest(bytes: Uint8Array): Promise<string> {
  if (!globalThis.crypto?.subtle) {
    throw new Error("Browser SHA-256 hashing requires HTTPS or localhost.");
  }
  const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes as BufferSource);
  const hex = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `sha256:${hex}`;
}

/** Send one needed file to either its signed GCS PUT URL or the local API PUT endpoint. */
async function sendUploadTarget(
  sessionId: string,
  target: UploadTarget,
  file: Blob,
  signal?: AbortSignal,
): Promise<void> {
  if (target.protocol === "put") {
    const match = API_PUT_PATH.exec(target.url);
    if (!match || decodeURIComponent(match[1]!) !== sessionId || Number(match[2]) !== target.ordinal) {
      throw new Error(`The upload server returned an unexpected upload path: ${target.url}`);
    }
    const response = await fetch(`${API_BASE_URL}/uploads/${encodeURIComponent(sessionId)}/files/${target.ordinal}`, {
      method: "PUT",
      body: file,
      signal,
    });
    if (!response.ok) {
      const payload: unknown = await response.json().catch(() => null);
      throw new DatasetRequestError(uploadErrorDetail(payload, response.status), response.status);
    }
    return;
  }
  let parsedUrl: URL;
  try {
    parsedUrl = new URL(target.url);
  } catch {
    throw new Error("The upload server returned an invalid upload URL.");
  }
  if (parsedUrl.protocol !== "https:") {
    throw new Error("The upload server returned a non-HTTPS upload URL.");
  }
  const response = await fetch(target.url, {
    method: "PUT",
    credentials: "omit",
    headers: { "x-goog-content-length-range": `${target.size},${target.size}` },
    body: file,
    signal,
  });
  if (!response.ok) {
    throw new DatasetRequestError(`Storage refused ${target.path} with HTTP ${response.status}.`, response.status);
  }
}

/** Extract a usable `session_id` string from a 2xx open payload so parse failures still cancel it. */
function openedSessionId(payload: unknown): string | null {
  if (!payload || typeof payload !== "object" || !("session_id" in payload)) return null;
  const { session_id: sessionId } = payload as { session_id: unknown };
  return typeof sessionId === "string" && sessionId.length > 0 ? sessionId : null;
}

/** Best-effort cancel of an unfinished upload session with a bounded one-shot deadline. */
async function cancelUploadSession(sessionId: string): Promise<void> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), CANCEL_TIMEOUT_MS);
  try {
    await fetch(`${API_BASE_URL}/uploads/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
      signal: controller.signal,
    });
  } catch {
    // Cleanup is best-effort; never mask the original upload error.
  } finally {
    clearTimeout(timer);
  }
}

/** Upload one trace group through `/uploads` (`kind: "trace_group"`), targets, PUTs, and finalize. */
export async function uploadTraceGroup(input: UploadTraceGroupInput): Promise<TraceGroup> {
  const folderName = input.folder?.trim();
  const folderId = input.folderId?.trim();
  if (!folderId && !folderName) throw new Error("Enter a folder name before uploading.");
  const label = input.label?.trim() || undefined;
  const normalized = normalizeTraceUploadFiles(input.files);
  assertSafeTraceFilenames(input.files, normalized);
  await rejectBarePathDependentTrace(normalized);

  input.onProgress?.({ phase: "hashing" });
  // Mask and hash one file at a time so raw bytes never leave the browser.
  const listed: { path: string; digest: string; size: number; executable: false }[] = [];
  const stagedBlobs: Blob[] = [];
  for (const { path, file } of normalized) {
    const { bytes, blob } = await maskTraceFile(file);
    listed.push({ path, digest: await sha256Digest(bytes), size: bytes.byteLength, executable: false });
    stagedBlobs.push(blob);
  }

  const openedResponse = await fetch(`${API_BASE_URL}/uploads`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      kind: "trace_group",
      ...(folderId ? { folder_id: folderId } : { folder: folderName }),
      ...(label ? { label } : {}),
      files: listed,
    }),
    signal: input.signal,
  });
  const openedPayload: unknown = await openedResponse.json().catch(() => null);
  if (!openedResponse.ok) {
    throw new DatasetRequestError(uploadErrorDetail(openedPayload, openedResponse.status), openedResponse.status);
  }
  let sessionId = openedSessionId(openedPayload);
  try {
    const session = parseUploadResponse(uploadSessionSchema, openedPayload);
    sessionId = session.session_id;
    let start: number | null = 0;
    let completed = 0;
    while (start !== null) {
      const targetsResponse = await fetch(
        `${API_BASE_URL}/uploads/${encodeURIComponent(session.session_id)}/targets?start=${start}`,
        { method: "GET", signal: input.signal },
      );
      const targetsPayload: unknown = await targetsResponse.json().catch(() => null);
      if (!targetsResponse.ok) {
        throw new DatasetRequestError(uploadErrorDetail(targetsPayload, targetsResponse.status), targetsResponse.status);
      }
      const page = parseUploadResponse(uploadTargetPageSchema, targetsPayload);
      const pageSignedAt = Date.now();
      for (let target of page.items) {
        if (target.protocol === "signed-put" && Date.now() - pageSignedAt > SIGNED_TARGET_FRESH_MS) {
          const refreshResponse = await fetch(
            `${API_BASE_URL}/uploads/${encodeURIComponent(session.session_id)}/targets?start=${target.ordinal}&limit=1`,
            { method: "GET", signal: input.signal },
          );
          const refreshPayload: unknown = await refreshResponse.json().catch(() => null);
          if (!refreshResponse.ok) {
            throw new DatasetRequestError(uploadErrorDetail(refreshPayload, refreshResponse.status), refreshResponse.status);
          }
          const refreshed = parseUploadResponse(uploadTargetPageSchema, refreshPayload).items[0];
          if (!refreshed) throw new Error("The upload server returned an unexpected response.");
          target = refreshed;
        }
        const expected = listed[target.ordinal];
        const staged = stagedBlobs[target.ordinal];
        if (!expected || !staged || target.path !== expected.path || target.size !== expected.size) {
          throw new Error("The upload server named a file this upload did not list.");
        }
        await sendUploadTarget(session.session_id, target, staged, input.signal);
        completed += 1;
        input.onProgress?.({ phase: "uploading", completed, total: session.needed_count });
      }
      start = page.next_start;
    }

    input.onProgress?.({ phase: "finalizing" });
    const finalizeResponse = await fetch(`${API_BASE_URL}/uploads/${encodeURIComponent(session.session_id)}/finalize`, {
      method: "POST",
      signal: input.signal,
    });
    const finalizePayload: unknown = await finalizeResponse.json().catch(() => null);
    if (!finalizeResponse.ok) {
      throw new DatasetRequestError(uploadErrorDetail(finalizePayload, finalizeResponse.status), finalizeResponse.status);
    }
    return parseUploadResponse(groupSchema, finalizePayload);
  } catch (cause) {
    if (sessionId) await cancelUploadSession(sessionId);
    throw cause;
  }
}
