import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { formatBytes } from "@/lib/utils";

import { DatasetRequestError, errorDetail } from "./dataset-client";
import type { HashWorkerRequest, HashWorkerResponse } from "./state-pack-hash.worker";

/** Portable State Pack ID grammar enforced by the refinement service (max 96 characters). */
export const STATE_PACK_ID_PATTERN = /^[a-z0-9][a-z0-9._-]{0,95}$/;
/** Plain ASCII entry filename enforced by the refinement service. */
export const SAFE_STATE_PACK_FILENAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
/** Canonical 64-character lowercase hexadecimal SHA-256 digest pattern. */
export const STATE_PACK_DIGEST_PATTERN = /^[0-9a-f]{64}$/;
/** Required files under `initial_state/` enforced by the refinement service. */
export const REQUIRED_STATE_PACK_INITIAL_FILES = ["board.json", "history.pack", "initial-state.json", "shallow"] as const;
/** Root manifest filename inside a State Pack folder. */
export const STATE_PACK_MANIFEST_NAME = "state-pack.json";
/** Optional inner initial-state manifest validated when present. */
export const STATE_PACK_INNER_MANIFEST_PATH = "initial_state/manifest.json";

// STA-2092 / STA-2133 (2027-01-02): mirrors the refinement service metadata limit and GE `_PACK_UPLOAD_BYTES` (1 MiB).
export const MAX_STATE_PACK_MANIFEST_BYTES = 1024 * 1024;

const STATE_PACKS_SECTION = "state-packs";
const GCS_ORIGIN = "https://storage.googleapis.com";
const STAGE_ROOT = "state-pack-uploads";
const BUCKET_NAME_PATTERN = /^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$/;
const OWNER_ROLE_PATTERN = /^[A-Za-z0-9._-]+$/;
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const UNREADABLE_RECEIPT = "Could not read the saved receipt. Check the library and retry with the same request ID if needed.";

const digestSchema = z.string().regex(STATE_PACK_DIGEST_PATTERN);
const uuidSchema = z.string().regex(UUID_PATTERN);
const nonNegIntSchema = z.number().int().nonnegative();
const neededBlobSchema = z.object({ sha256: digestSchema, bytes: nonNegIntSchema });
const statePackSaveReceiptSchema = z.looseObject({ section: z.literal(STATE_PACKS_SECTION), id: z.string(), revision: digestSchema });
const openSessionSchema = z.union([
  z.object({ receipt: statePackSaveReceiptSchema }),
  z.object({ upload_id: uuidSchema, expires_at: z.string().min(1), revision: digestSchema, needed: z.array(neededBlobSchema) }),
]);
const uploadTargetSchema = z.object({
  sha256: digestSchema, bytes: nonNegIntSchema, method: z.literal("PUT"), url: z.string().min(1),
  headers: z.record(z.string(), z.string()), expires_at: z.string().min(1),
});
const cancelResponseSchema = z.union([z.object({ cancelled: z.literal(true) }), statePackSaveReceiptSchema]);
const incompleteConflictSchema = z.object({ detail: z.object({ error: z.literal("upload_incomplete"), needed: z.array(neededBlobSchema) }) });

/** One dropped or picked file paired with its browser-reported relative path. */
export interface PickedStatePackFile { readonly path: string; readonly file: File; }
/** One manifest-declared file verified locally by streaming SHA-256. */
export interface StagedStatePackEntry {
  readonly path: string; readonly table: "files" | "scenario_files"; readonly bytes: number; readonly sha256: string; readonly file: File;
}
/** Distinct content-addressed blob referenced by one or more manifest entries. */
export interface StagedStatePackBlob { readonly sha256: string; readonly bytes: number; readonly file: File; readonly paths: readonly string[]; }
/** Validated State Pack folder ready for explicit direct-to-GCS upload. */
export interface StagedStatePack {
  readonly packId: string; readonly rootName: string; readonly name: string; readonly gym?: string; readonly project?: string; readonly saveId?: string;
  readonly privacy: { readonly sanitized: true; readonly tier?: string; readonly redacted?: boolean; readonly containsDbDump: boolean; readonly excludedCount?: number };
  readonly rawManifestBytes: Uint8Array<ArrayBuffer>; readonly entries: readonly StagedStatePackEntry[];
  readonly blobs: ReadonlyMap<string, StagedStatePackBlob>; readonly totalBytes: number;
}
/** Chunk-level streaming SHA-256 progress emitted while checking a local folder. */
export interface StatePackHashProgress {
  readonly filePath: string; readonly fileIndex: number; readonly fileCount: number;
  readonly fileBytesRead: number; readonly fileTotalBytes: number; readonly totalBytesRead: number; readonly totalBytes: number;
}
/** Per-file transfer progress emitted during direct-to-GCS upload. */
export interface StatePackTransferProgress {
  readonly phase: "opening" | "uploading" | "finalizing"; readonly completedFiles: number; readonly totalFiles: number;
  readonly skippedFiles: number; readonly currentPath?: string;
  readonly digestStatus?: Readonly<Record<string, "reused" | "pending" | "uploading" | "uploaded">>;
}
/** Active direct-upload identifiers and progress retained across retries and cancellation. */
export interface StatePackUploadSessionRef {
  readonly requestId: string;
  readonly uploadId?: string;
  readonly reusedDigests?: readonly string[];
  readonly uploadedDigests?: readonly string[];
}
/** Missing digest pair returned by open or `409 upload_incomplete`. */
export type NeededStatePackBlob = z.infer<typeof neededBlobSchema>;
/** Committed State Pack receipt returned by open replay, finalize, or cancel race. */
export type StatePackSaveReceipt = z.infer<typeof statePackSaveReceiptSchema>;
/** Signed PUT target issued just in time for one missing digest. */
export type StatePackUploadTarget = z.infer<typeof uploadTargetSchema>;

/** 409 conflict carrying the exact missing digest/size pairs still required by finalize. */
export class StatePackUploadIncompleteError extends DatasetRequestError {
  /** Retain the validated missing digest pairs for retargeting. */
  constructor(readonly needed: readonly NeededStatePackBlob[]) { super("upload_incomplete", 409); this.name = "StatePackUploadIncompleteError"; }
}

/** Terminal staged-byte mismatch after best-effort cancellation; caller must open a new UUID. */
export class StatePackStagedMismatchError extends DatasetRequestError {
  /** Mark a rejected staged upload that requires a fresh session UUID. */
  constructor(message: string) { super(message, 422); this.name = "StatePackStagedMismatchError"; }
}

/** Direct Cloud Storage PUT refusal kept distinct from GE API HTTP statuses. */
export class StatePackStorageError extends DatasetRequestError {
  /** Record a redacted Cloud Storage HTTP refusal without conflating it with GE auth or routing errors. */
  constructor(message: string, status: number) { super(message, status); this.name = "StatePackStorageError"; }
}

/** Create an AbortError consistent across browser and jsdom runtimes. */
function abortError(): Error {
  return typeof DOMException === "function" ? new DOMException("Aborted", "AbortError") : Object.assign(new Error("Aborted"), { name: "AbortError" });
}

/** Check whether an unknown value is a plain JSON object record. */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Decode strict UTF-8 bytes and parse a JSON object with a contextual label. */
function decodeJsonObject(bytes: Uint8Array<ArrayBuffer>, label: string): Record<string, unknown> {
  let text: string;
  try { text = new TextDecoder("utf-8", { fatal: true }).decode(bytes); } catch { throw new Error(`${label} is not valid UTF-8.`); }
  let parsed: unknown;
  try { parsed = JSON.parse(text); } catch { throw new Error(`${label} is not valid JSON.`); }
  if (!isRecord(parsed)) throw new Error(`${label} must be a JSON object.`);
  return parsed;
}

/** Read at most `maxBytes` from a Blob stream without buffering oversized inputs. */
async function readBoundedBytes(file: Blob, maxBytes: number, signal?: AbortSignal): Promise<Uint8Array<ArrayBuffer>> {
  if (file.size > maxBytes) throw new Error(`Manifest exceeds the ${formatBytes(maxBytes)} limit.`);
  const reader = file.stream().getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  const onAbort = () => void reader.cancel("Aborted");
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    while (true) {
      if (signal?.aborted) throw abortError();
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || value.byteLength === 0) continue;
      total += value.byteLength;
      if (total > maxBytes) { await reader.cancel("Too large"); throw new Error(`Manifest exceeds the ${formatBytes(maxBytes)} limit.`); }
      chunks.push(value);
    }
  } finally {
    signal?.removeEventListener("abort", onAbort);
    try { reader.releaseLock(); } catch { /* Lock may already be released on cancel. */ }
  }
  if (signal?.aborted) throw abortError();
  const out = new Uint8Array(new ArrayBuffer(total));
  let offset = 0;
  for (const chunk of chunks) { out.set(chunk, offset); offset += chunk.byteLength; }
  return out;
}

/** Stream one Blob through incremental SHA-256 directly on the current thread (jsdom fallback). */
async function hashBlobInline(
  file: Blob,
  onChunk: (bytesRead: number) => void,
  signal?: AbortSignal,
): Promise<{ readonly bytes: number; readonly sha256: string }> {
  if (signal?.aborted) throw abortError();
  const reader = file.stream().getReader();
  const hasher = sha256.create();
  let bytesRead = 0;
  const onAbort = () => void reader.cancel("Aborted");
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    while (true) {
      if (signal?.aborted) throw abortError();
      const { done, value } = await reader.read();
      if (done) break;
      if (value && value.byteLength > 0) { hasher.update(value); bytesRead += value.byteLength; onChunk(bytesRead); }
    }
  } finally {
    signal?.removeEventListener("abort", onAbort);
    try { reader.releaseLock(); } catch { /* Lock may already be released on cancel. */ }
  }
  if (signal?.aborted) throw abortError();
  return { bytes: bytesRead, sha256: bytesToHex(hasher.digest()) };
}

/** Stream one Blob through the dedicated SHA-256 worker when available, or inline fallback. */
export async function hashFileStreaming(
  file: Blob,
  onChunk: (bytesRead: number) => void,
  signal?: AbortSignal,
): Promise<{ readonly bytes: number; readonly sha256: string }> {
  if (signal?.aborted) throw abortError();
  if (typeof Worker !== "function") return hashBlobInline(file, onChunk, signal);
  let worker: Worker;
  try { worker = new Worker(new URL("./state-pack-hash.worker.ts", import.meta.url), { type: "module" }); }
  catch { return hashBlobInline(file, onChunk, signal); }
  const requestId = 1;
  return new Promise<{ readonly bytes: number; readonly sha256: string }>((resolve, reject) => {
    const cleanup = () => { signal?.removeEventListener("abort", onAbort); worker.terminate(); };
    const onAbort = () => {
      try { worker.postMessage({ type: "abort", id: requestId } satisfies HashWorkerRequest); } catch { /* Worker terminating. */ }
      cleanup();
      reject(abortError());
    };
    signal?.addEventListener("abort", onAbort, { once: true });
    worker.onmessage = (event: MessageEvent<HashWorkerResponse>) => {
      const msg = event.data;
      if (msg.id !== requestId) return;
      if (msg.type === "progress") { onChunk(msg.bytesRead); return; }
      cleanup();
      if (msg.type === "done") resolve({ bytes: msg.bytes, sha256: msg.sha256 });
      else reject(new Error(msg.message));
    };
    worker.onerror = () => { cleanup(); void hashBlobInline(file, onChunk, signal).then(resolve, reject); };
    worker.postMessage({ type: "hash", id: requestId, file } satisfies HashWorkerRequest);
  });
}

/** Strip only the single selected top-level folder segment and reject ambiguous or unsafe roots. */
export function stripSingleRootFolder(picked: readonly PickedStatePackFile[]): {
  readonly rootName: string; readonly files: ReadonlyMap<string, File>;
} {
  if (picked.length === 0) throw new Error("Select or drop a complete State Pack folder containing state-pack.json.");
  if (picked.length === 1 && /\.(?:tar\.gz|tgz)$/i.test(picked[0]!.file.name)) {
    throw new Error("Prepared .tar.gz archives cannot be dropped here. Extract the archive locally to a folder and drop or select the folder instead.");
  }
  let rootName: string | null = null;
  const files = new Map<string, File>();
  const folded = new Set<string>();
  for (const item of picked) {
    const rawPath = item.path.replace(/^\/+/, "");
    if (!rawPath || rawPath.includes("\\") || rawPath.includes("\0")) throw new Error(`Unsafe file path "${item.path}" in dropped folder.`);
    const segments = rawPath.split("/");
    if (segments.some((seg) => !seg || seg === "." || seg === "..")) throw new Error(`Unsafe relative path "${item.path}" in dropped folder.`);
    if (segments.length < 2) throw new Error(`Drop or select one complete State Pack folder instead of loose file "${item.path}".`);
    const first = segments[0]!;
    if (rootName === null) rootName = first;
    else if (rootName !== first) throw new Error("Ambiguous folder selection: drop or select a single State Pack folder at a time.");
    const relative = segments.slice(1).join("/");
    const lower = relative.toLowerCase();
    if (folded.has(lower)) throw new Error(`Duplicate path "${relative}" in State Pack folder.`);
    folded.add(lower);
    files.set(relative, item.file);
  }
  return { rootName: rootName!, files };
}

/** Validate `initial_state/manifest.json` bytes against the outer manifest and initial file digests. */
function validateInnerManifest(
  manifest: Record<string, unknown>,
  initialEntries: ReadonlyMap<string, { readonly sha256: string; readonly bytes: number }>,
  rawInnerBytes: Uint8Array<ArrayBuffer>,
): void {
  const parsed = decodeJsonObject(rawInnerBytes, STATE_PACK_INNER_MANIFEST_PATH);
  const saveId = manifest.save_id;
  if (typeof saveId !== "string" || !saveId || parsed.save_id !== saveId) {
    throw new Error(`${STATE_PACK_INNER_MANIFEST_PATH} save_id does not match state-pack.json.`);
  }
  if (parsed.git_history !== "history.pack") throw new Error(`${STATE_PACK_INNER_MANIFEST_PATH} must declare git_history as "history.pack".`);
  if (!isRecord(parsed.files)) throw new Error(`${STATE_PACK_INNER_MANIFEST_PATH} is missing its files map.`);
  const expected = new Map<string, string>();
  for (const [path, entry] of initialEntries) {
    if (path !== STATE_PACK_INNER_MANIFEST_PATH) expected.set(path.slice("initial_state/".length), entry.sha256);
  }
  if (Object.keys(parsed.files).length !== expected.size) throw new Error(`${STATE_PACK_INNER_MANIFEST_PATH} file list does not match state-pack.json.`);
  for (const [leaf, expectedDigest] of expected) {
    if (parsed.files[leaf] !== expectedDigest) throw new Error(`${STATE_PACK_INNER_MANIFEST_PATH} digest mismatch for ${leaf}.`);
  }
}

/** Validate a dropped or picked State Pack folder locally and verify every file by streaming SHA-256. */
export async function validateAndStageStatePackFolder(
  picked: readonly PickedStatePackFile[],
  options?: { readonly signal?: AbortSignal; readonly onHashProgress?: (progress: StatePackHashProgress) => void },
): Promise<StagedStatePack> {
  const { rootName, files: localFiles } = stripSingleRootFolder(picked);
  const manifestFile = localFiles.get(STATE_PACK_MANIFEST_NAME);
  if (!manifestFile) {
    throw new Error(`Missing root ${STATE_PACK_MANIFEST_NAME}. Drop or select the State Pack folder directly (do not wrap it in an extra folder).`);
  }
  const rawManifestBytes = await readBoundedBytes(manifestFile, MAX_STATE_PACK_MANIFEST_BYTES, options?.signal);
  const parsed = decodeJsonObject(rawManifestBytes, STATE_PACK_MANIFEST_NAME);
  if (typeof parsed.schema_version !== "number" || !Number.isInteger(parsed.schema_version) || parsed.schema_version !== 1) {
    throw new Error(`${STATE_PACK_MANIFEST_NAME} requires integer schema_version 1.`);
  }
  const packId = parsed.id;
  if (typeof packId !== "string" || !STATE_PACK_ID_PATTERN.test(packId)) {
    throw new Error("State Pack id must start with a lowercase letter or digit and use only [a-z0-9._-] (max 96 chars).");
  }
  const privacy = parsed.privacy;
  if (!isRecord(privacy) || privacy.sanitized !== true) throw new Error("State Pack requires privacy.sanitized set to true before uploading.");
  if (!isRecord(parsed.files) || !isRecord(parsed.scenario_files)) {
    throw new Error(`${STATE_PACK_MANIFEST_NAME} must include both files and scenario_files tables.`);
  }

  const declared = new Map<string, { readonly table: "files" | "scenario_files"; readonly sha256: string; readonly bytes: number }>();
  const initialEntries = new Map<string, { readonly sha256: string; readonly bytes: number }>();
  const foldedDeclared = new Set<string>();
  const blobSizes = new Map<string, number>();

  for (const [tableName, folder, table] of [
    ["files", "initial_state", parsed.files],
    ["scenario_files", "scenario", parsed.scenario_files],
  ] as const) {
    for (const [path, rawEntry] of Object.entries(table)) {
      const parts = path.split("/");
      if (parts.length !== 2 || parts[0] !== folder || !SAFE_STATE_PACK_FILENAME.test(parts[1]!)) {
        throw new Error(`Unsafe ${tableName} path "${path}" in ${STATE_PACK_MANIFEST_NAME}.`);
      }
      const lower = path.toLowerCase();
      if (foldedDeclared.has(lower)) throw new Error(`Duplicate case-alias path "${path}" in ${STATE_PACK_MANIFEST_NAME}.`);
      foldedDeclared.add(lower);
      if (!isRecord(rawEntry)) throw new Error(`Invalid entry metadata for "${path}".`);
      const digest = rawEntry.sha256;
      const size = rawEntry.bytes;
      if (typeof digest !== "string" || !STATE_PACK_DIGEST_PATTERN.test(digest)) throw new Error(`Invalid sha256 digest for "${path}".`);
      if (typeof size !== "number" || !Number.isSafeInteger(size) || size < 0) throw new Error(`Invalid byte length for "${path}".`);
      const seenSize = blobSizes.get(digest);
      if (seenSize !== undefined && seenSize !== size) throw new Error(`Conflicting byte lengths declared for digest ${digest.slice(0, 12)}.`);
      blobSizes.set(digest, size);
      declared.set(path, { table: tableName, sha256: digest, bytes: size });
      if (tableName === "files") initialEntries.set(path, { sha256: digest, bytes: size });
    }
  }

  for (const required of REQUIRED_STATE_PACK_INITIAL_FILES) {
    if (!initialEntries.has(`initial_state/${required}`)) {
      throw new Error(`Missing required initial_state/${required} declaration in ${STATE_PACK_MANIFEST_NAME}.`);
    }
  }
  for (const localPath of localFiles.keys()) {
    if (localPath !== STATE_PACK_MANIFEST_NAME && !declared.has(localPath)) {
      throw new Error(`Undeclared extra file "${localPath}" found in State Pack folder.`);
    }
  }

  const orderedPaths = [...declared.keys()].sort((left, right) => (left < right ? -1 : left > right ? 1 : 0));
  const stagedEntries: StagedStatePackEntry[] = [];
  let totalBytes = 0;
  for (const path of orderedPaths) {
    const meta = declared.get(path)!;
    const localFile = localFiles.get(path);
    if (!localFile) throw new Error(`Declared file "${path}" is missing from the selected folder.`);
    if (localFile.size !== meta.bytes) throw new Error(`Size mismatch for "${path}": expected ${meta.bytes} bytes, found ${localFile.size} bytes.`);
    totalBytes += meta.bytes;
    stagedEntries.push({ path, table: meta.table, bytes: meta.bytes, sha256: meta.sha256, file: localFile });
  }

  const innerEntry = declared.get(STATE_PACK_INNER_MANIFEST_PATH);
  if (innerEntry) {
    if (innerEntry.bytes > MAX_STATE_PACK_MANIFEST_BYTES) {
      throw new Error(`${STATE_PACK_INNER_MANIFEST_PATH} exceeds the ${formatBytes(MAX_STATE_PACK_MANIFEST_BYTES)} limit.`);
    }
    const innerBytes = await readBoundedBytes(localFiles.get(STATE_PACK_INNER_MANIFEST_PATH)!, MAX_STATE_PACK_MANIFEST_BYTES, options?.signal);
    validateInnerManifest(parsed, initialEntries, innerBytes);
  }

  // Stream-hash one file at a time so large history packs or DB dumps are never buffered in RAM.
  let completedBytes = 0;
  for (let index = 0; index < stagedEntries.length; index += 1) {
    const entry = stagedEntries[index]!;
    options?.onHashProgress?.({ filePath: entry.path, fileIndex: index, fileCount: stagedEntries.length, fileBytesRead: 0, fileTotalBytes: entry.bytes, totalBytesRead: completedBytes, totalBytes });
    const hashed = await hashFileStreaming(
      entry.file,
      (fileBytesRead) => options?.onHashProgress?.({ filePath: entry.path, fileIndex: index, fileCount: stagedEntries.length, fileBytesRead, fileTotalBytes: entry.bytes, totalBytesRead: completedBytes + fileBytesRead, totalBytes }),
      options?.signal,
    );
    if (hashed.bytes !== entry.bytes) throw new Error(`Byte count changed while reading "${entry.path}" (${hashed.bytes} vs ${entry.bytes}).`);
    if (hashed.sha256 !== entry.sha256) throw new Error(`SHA-256 mismatch for "${entry.path}". Local file contents do not match ${STATE_PACK_MANIFEST_NAME}.`);
    completedBytes += hashed.bytes;
  }

  const blobs = new Map<string, StagedStatePackBlob>();
  for (const entry of stagedEntries) {
    const existing = blobs.get(entry.sha256);
    blobs.set(entry.sha256, existing ? { ...existing, paths: [...existing.paths, entry.path] } : { sha256: entry.sha256, bytes: entry.bytes, file: entry.file, paths: [entry.path] });
  }
  const str = (v: unknown) => (typeof v === "string" && v.trim() ? v.trim() : undefined);
  return {
    packId, rootName, name: str(parsed.name) ?? packId, gym: str(parsed.gym), project: str(parsed.project), saveId: str(parsed.save_id),
    privacy: {
      sanitized: true, tier: str(privacy.tier), redacted: typeof privacy.redacted === "boolean" ? privacy.redacted : undefined,
      containsDbDump: declared.has("initial_state/application.dump"),
      excludedCount: typeof privacy.excluded_count === "number" && Number.isSafeInteger(privacy.excluded_count) && privacy.excluded_count >= 0 ? privacy.excluded_count : undefined,
    },
    rawManifestBytes, entries: stagedEntries, blobs, totalBytes,
  };
}

/** Validate a signed GCS PUT target against strict origin, path, digest, size and header rules. */
export function validateSignedPutTarget(
  target: StatePackUploadTarget,
  expected: { readonly uploadId: string; readonly sha256: string; readonly bytes: number },
): Readonly<Record<string, string>> {
  if (target.method !== "PUT") throw new Error("Upload server returned an unexpected storage upload method.");
  if (target.sha256 !== expected.sha256 || target.bytes !== expected.bytes) throw new Error("Upload server returned mismatched storage target metadata.");
  if (!Number.isFinite(Date.parse(target.expires_at))) throw new Error("Upload server returned an invalid target expiry.");
  let parsedUrl: URL;
  try { parsedUrl = new URL(target.url); } catch { throw new Error("Upload server returned a malformed storage URL."); }
  if (parsedUrl.protocol !== "https:" || parsedUrl.origin !== GCS_ORIGIN || parsedUrl.username || parsedUrl.password) {
    throw new Error("Upload server returned a storage URL outside https://storage.googleapis.com.");
  }
  const lowerPath = parsedUrl.pathname.toLowerCase();
  if (lowerPath.includes("%2f") || lowerPath.includes("%5c") || lowerPath.includes("..")) throw new Error("Upload server returned an unsafe storage object path.");
  const segments = parsedUrl.pathname.replace(/^\/+/, "").split("/");
  if (segments.length !== 5 || !BUCKET_NAME_PATTERN.test(segments[0]!) || segments[1] !== STAGE_ROOT || !OWNER_ROLE_PATTERN.test(segments[2]!) || segments[3] !== expected.uploadId || segments[4] !== expected.sha256) {
    throw new Error("Upload server returned an unexpected storage staging path.");
  }
  const headerEntries = Object.entries(target.headers);
  if (headerEntries.length !== 3) throw new Error("Upload server returned an unexpected storage header set.");
  const normalized = new Map(headerEntries.map(([key, value]) => [key.toLowerCase(), value]));
  const expectedRange = `${expected.bytes},${expected.bytes}`;
  if (normalized.get("content-type") !== "application/octet-stream" || normalized.get("x-goog-content-length-range") !== expectedRange || normalized.get("x-goog-if-generation-match") !== "0") {
    throw new Error("Upload server returned unexpected signed storage headers.");
  }
  return { "Content-Type": "application/octet-stream", "x-goog-content-length-range": expectedRange, "x-goog-if-generation-match": "0" };
}

/** Parse a JSON body while rethrowing AbortError cleanly. */
async function readJsonPayload(response: Response): Promise<unknown> {
  return response.json().catch((cause: unknown) => {
    if (cause && typeof cause === "object" && "name" in cause && cause.name === "AbortError") throw cause;
    return null;
  });
}

/** Open or recover a direct State Pack upload session using raw UTF-8 `state-pack.json` bytes. */
export async function openStatePackUpload(
  packId: string,
  requestId: string,
  rawManifestBytes: Uint8Array<ArrayBuffer>,
  signal?: AbortSignal,
): Promise<
  | { readonly kind: "receipt"; readonly receipt: StatePackSaveReceipt }
  | { readonly kind: "open"; readonly uploadId: string; readonly expiresAt: string; readonly revision: string; readonly needed: readonly NeededStatePackBlob[] }
> {
  if (!STATE_PACK_ID_PATTERN.test(packId)) throw new Error("Invalid State Pack ID.");
  const checkedRequest = uuidSchema.parse(requestId);
  if (rawManifestBytes.byteLength > MAX_STATE_PACK_MANIFEST_BYTES) throw new Error(`Manifest exceeds the ${formatBytes(MAX_STATE_PACK_MANIFEST_BYTES)} limit.`);
  const response = await fetch(
    `${API_BASE_URL}/refinement/eval-artifacts/state-packs/${encodeURIComponent(packId)}/uploads?request_id=${encodeURIComponent(checkedRequest)}`,
    { method: "POST", headers: { "Content-Type": "application/json" }, body: new Blob([rawManifestBytes], { type: "application/json" }), signal },
  );
  const payload = await readJsonPayload(response);
  if (!response.ok) throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  const parsed = openSessionSchema.safeParse(payload);
  if (!parsed.success) throw new DatasetRequestError(UNREADABLE_RECEIPT, response.status);
  if ("receipt" in parsed.data) {
    if (parsed.data.receipt.id !== packId) throw new DatasetRequestError(UNREADABLE_RECEIPT, response.status);
    return { kind: "receipt", receipt: parsed.data.receipt };
  }
  return { kind: "open", uploadId: parsed.data.upload_id, expiresAt: parsed.data.expires_at, revision: parsed.data.revision, needed: parsed.data.needed };
}

/** Request one short-lived signed PUT target for a missing digest (never cached). */
export async function requestStatePackTarget(
  packId: string, uploadId: string, requestId: string, digest: string, signal?: AbortSignal,
): Promise<StatePackUploadTarget> {
  if (!STATE_PACK_ID_PATTERN.test(packId)) throw new Error("Invalid State Pack ID.");
  const checkedUpload = uuidSchema.parse(uploadId);
  const checkedRequest = uuidSchema.parse(requestId);
  const checkedDigest = digestSchema.parse(digest);
  const response = await fetch(
    `${API_BASE_URL}/refinement/eval-artifacts/state-packs/${encodeURIComponent(packId)}/uploads/${encodeURIComponent(checkedUpload)}/target?request_id=${encodeURIComponent(checkedRequest)}`,
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ sha256: checkedDigest }), signal },
  );
  const payload = await readJsonPayload(response);
  if (!response.ok) throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  const parsed = uploadTargetSchema.safeParse(payload);
  if (!parsed.success) throw new DatasetRequestError("Could not read upload target from server.", response.status);
  return parsed.data;
}

/** Send one local File body directly to a validated GCS signed PUT URL with no credentials or redirects. */
export async function putStatePackBlob(
  target: StatePackUploadTarget,
  expected: { readonly uploadId: string; readonly sha256: string; readonly bytes: number },
  file: File,
  signal?: AbortSignal,
): Promise<{ readonly outcome: "uploaded" | "ambiguous" | "refresh"; readonly status?: number }> {
  const headers = validateSignedPutTarget(target, expected);
  let response: Response;
  try {
    response = await fetch(target.url, { method: "PUT", credentials: "omit", redirect: "error", referrerPolicy: "no-referrer", headers, body: file, signal });
  } catch (cause) {
    if (cause && typeof cause === "object" && "name" in cause && cause.name === "AbortError") throw cause;
    // Lost replies or network drops are ambiguous; finalize verifies whether the object landed.
    return { outcome: "ambiguous" };
  }
  if (response.ok) return { outcome: "uploaded" };
  if (response.status === 412) return { outcome: "ambiguous" };
  if (response.status === 403 || response.status === 400) return { outcome: "refresh", status: response.status };
  // Never disclose signed URLs or raw storage XML responses in client errors.
  throw new StatePackStorageError(`Direct storage upload failed with HTTP ${response.status}.`, response.status);
}

/** Finalize staged State Pack blobs into the owner's library or return the committed receipt. */
export async function finalizeStatePackUpload(
  packId: string, uploadId: string, requestId: string, signal?: AbortSignal,
): Promise<StatePackSaveReceipt> {
  if (!STATE_PACK_ID_PATTERN.test(packId)) throw new Error("Invalid State Pack ID.");
  const checkedUpload = uuidSchema.parse(uploadId);
  const checkedRequest = uuidSchema.parse(requestId);
  const response = await fetch(
    `${API_BASE_URL}/refinement/eval-artifacts/state-packs/${encodeURIComponent(packId)}/uploads/${encodeURIComponent(checkedUpload)}/finalize`,
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ request_id: checkedRequest }), signal },
  );
  const payload = await readJsonPayload(response);
  if (!response.ok) {
    if (response.status === 409) {
      const incomplete = incompleteConflictSchema.safeParse(payload);
      if (incomplete.success) throw new StatePackUploadIncompleteError(incomplete.data.detail.needed);
    }
    throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  }
  const parsed = statePackSaveReceiptSchema.safeParse(payload);
  if (parsed.success && parsed.data.id === packId) return parsed.data;
  throw new DatasetRequestError(UNREADABLE_RECEIPT, response.status);
}

/** Cancel an active State Pack staging session or return the saved receipt if publication won. */
export async function cancelStatePackUpload(
  packId: string, uploadId: string, requestId: string, signal?: AbortSignal,
): Promise<{ readonly kind: "cancelled" } | { readonly kind: "receipt"; readonly receipt: StatePackSaveReceipt }> {
  if (!STATE_PACK_ID_PATTERN.test(packId)) throw new Error("Invalid State Pack ID.");
  const checkedUpload = uuidSchema.parse(uploadId);
  const checkedRequest = uuidSchema.parse(requestId);
  const response = await fetch(
    `${API_BASE_URL}/refinement/eval-artifacts/state-packs/${encodeURIComponent(packId)}/uploads/${encodeURIComponent(checkedUpload)}/cancel`,
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ request_id: checkedRequest }), signal },
  );
  const payload = await readJsonPayload(response);
  if (!response.ok) throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  const parsed = cancelResponseSchema.safeParse(payload);
  if (!parsed.success) throw new DatasetRequestError("Could not confirm upload cancellation.", response.status);
  if ("cancelled" in parsed.data) return { kind: "cancelled" };
  if (parsed.data.id !== packId) throw new DatasetRequestError(UNREADABLE_RECEIPT, response.status);
  return { kind: "receipt", receipt: parsed.data };
}

/** Confirm every server-requested digest belongs to the local staged pack with matching byte size. */
function checkNeededAgainstStaged(needed: readonly NeededStatePackBlob[], staged: StagedStatePack): readonly StagedStatePackBlob[] {
  return needed.map((item) => {
    const local = staged.blobs.get(item.sha256);
    if (!local || local.bytes !== item.bytes) throw new Error("Upload server requested an unexpected file digest or byte length.");
    return local;
  });
}

/** Upload one missing blob, refreshing the signed target once when storage refuses with 400/403. */
async function transferOneBlob(packId: string, uploadId: string, requestId: string, blob: StagedStatePackBlob, signal?: AbortSignal): Promise<void> {
  let refreshed = false;
  while (true) {
    const target = await requestStatePackTarget(packId, uploadId, requestId, blob.sha256, signal);
    const result = await putStatePackBlob(target, { uploadId, sha256: blob.sha256, bytes: blob.bytes }, blob.file, signal);
    if (result.outcome === "uploaded" || result.outcome === "ambiguous") return;
    if (refreshed) {
      const status = result.status ?? 403;
      throw new StatePackStorageError(`Storage refused the upload target (HTTP ${status}). Retry or start a new upload.`, status);
    }
    refreshed = true;
  }
}

/** Execute the full manifest-first direct-to-GCS State Pack upload workflow. */
export async function uploadStagedStatePack(input: {
  readonly staged: StagedStatePack; readonly session?: StatePackUploadSessionRef; readonly signal?: AbortSignal;
  readonly onSession?: (session: StatePackUploadSessionRef) => void; readonly onProgress?: (progress: StatePackTransferProgress) => void;
}): Promise<{ readonly receipt: StatePackSaveReceipt; readonly uploadedCount: number; readonly skippedCount: number }> {
  const { staged, signal } = input;
  const requestId = input.session?.requestId ?? crypto.randomUUID();
  let uploadId = input.session?.uploadId;
  const reusedSet = new Set(input.session?.reusedDigests ?? []);
  const uploadedSet = new Set(input.session?.uploadedDigests ?? []);
  const emitSession = () => input.onSession?.({ requestId, uploadId, reusedDigests: [...reusedSet], uploadedDigests: [...uploadedSet] });
  emitSession();

  const digestStatus: Record<string, "reused" | "pending" | "uploading" | "uploaded"> = {};
  for (const digest of staged.blobs.keys()) {
    digestStatus[digest] = uploadedSet.has(digest) ? "uploaded" : reusedSet.has(digest) ? "reused" : "pending";
  }
  let toTransfer: readonly StagedStatePackBlob[] = [];

  if (!uploadId) {
    input.onProgress?.({ phase: "opening", completedFiles: 0, totalFiles: 0, skippedFiles: 0, digestStatus: { ...digestStatus } });
    const opened = await openStatePackUpload(staged.packId, requestId, staged.rawManifestBytes, signal);
    if (opened.kind === "receipt") return { receipt: opened.receipt, uploadedCount: uploadedSet.size, skippedCount: staged.blobs.size - uploadedSet.size };
    uploadId = opened.uploadId;
    toTransfer = checkNeededAgainstStaged(opened.needed, staged);
    const neededSet = new Set(toTransfer.map((blob) => blob.sha256));
    reusedSet.clear();
    for (const digest of staged.blobs.keys()) {
      if (!neededSet.has(digest)) { reusedSet.add(digest); digestStatus[digest] = "reused"; }
      else digestStatus[digest] = "pending";
    }
    emitSession();
    if (signal?.aborted) throw abortError();
  }

  /** Transfer a batch of missing blobs sequentially and report completed-file progress. */
  const sendBatch = async (batch: readonly StagedStatePackBlob[]) => {
    let completed = 0;
    for (const blob of batch) {
      digestStatus[blob.sha256] = "uploading";
      input.onProgress?.({ phase: "uploading", completedFiles: completed, totalFiles: batch.length, skippedFiles: reusedSet.size, currentPath: blob.paths[0], digestStatus: { ...digestStatus } });
      await transferOneBlob(staged.packId, uploadId!, requestId, blob, signal);
      digestStatus[blob.sha256] = "uploaded";
      uploadedSet.add(blob.sha256);
      reusedSet.delete(blob.sha256);
      emitSession();
      completed += 1;
      input.onProgress?.({ phase: "uploading", completedFiles: completed, totalFiles: batch.length, skippedFiles: reusedSet.size, currentPath: blob.paths[0], digestStatus: { ...digestStatus } });
    }
  };

  if (toTransfer.length > 0) await sendBatch(toTransfer);

  const retargeted = new Set<string>();
  while (true) {
    input.onProgress?.({ phase: "finalizing", completedFiles: uploadedSet.size, totalFiles: Math.max(uploadedSet.size, toTransfer.length), skippedFiles: reusedSet.size, digestStatus: { ...digestStatus } });
    try {
      const receipt = await finalizeStatePackUpload(staged.packId, uploadId, requestId, signal);
      return { receipt, uploadedCount: uploadedSet.size, skippedCount: reusedSet.size };
    } catch (cause) {
      if (cause instanceof StatePackUploadIncompleteError) {
        const missing = checkNeededAgainstStaged(cause.needed, staged);
        if (missing.length === 0 || !missing.some((blob) => !retargeted.has(blob.sha256))) throw cause;
        for (const blob of missing) {
          retargeted.add(blob.sha256);
          reusedSet.delete(blob.sha256);
          uploadedSet.delete(blob.sha256);
          digestStatus[blob.sha256] = "pending";
        }
        emitSession();
        await sendBatch(missing);
        continue;
      }
      if (cause instanceof DatasetRequestError && cause.status === 422) {
        // Staged bytes failed server verification: cancel this session and require a new UUID.
        try { await cancelStatePackUpload(staged.packId, uploadId, requestId); } catch { /* Best-effort cleanup. */ }
        throw new StatePackStagedMismatchError("Staged files failed server verification. Upload session was cancelled; retry to start a new upload.");
      }
      throw cause;
    }
  }
}
