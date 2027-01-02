import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { formatBytes } from "@/lib/utils";

import { DatasetRequestError, errorDetail } from "./dataset-client";
import { packTarGz, tarUncompressedBytes, type TarGzEntry } from "./tar-gz";

/** Portable ID grammar enforced by T2S `check_artifact_id` (max 96 characters). */
export const STATE_ITEM_ID_PATTERN = /^[a-z0-9][a-z0-9._-]{0,95}$/;
/** Plain ASCII fixture leaf grammar enforced by T2S `SAFE_FILE_RE` (excludes `.env*`). */
export const SAFE_STATE_ITEM_FILENAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
/** Allowed UTF-8 fixture suffixes accepted by T2S `state_item_ingress`. */
export const ALLOWED_STATE_ITEM_SUFFIXES = [".csv", ".json", ".sql", ".txt"] as const;
/** Optional notes path inside a manual state-items archive. */
export const STATE_ITEM_NOTES_FILENAME = "notes.txt";

// STA-2121 (2027-01-01): T2S `JSON_BYTES` caps JSON fixtures and `artifact.json` at 1 MiB.
export const MAX_STATE_ITEM_JSON_BYTES = 1024 * 1024;
// STA-2121 (2027-01-01): T2S `TEXT_BYTES` caps CSV, SQL and TXT fixtures at 2 MiB.
export const MAX_STATE_ITEM_TEXT_BYTES = 2 * 1024 * 1024;
// STA-2092 / STA-2121 (2027-01-01): GE bridge and T2S `COMPRESSED` cap gzip uploads at 16 MiB.
export const MAX_STATE_ITEMS_COMPRESSED_BYTES = 16 * 1024 * 1024;
// STA-2092 / STA-2121 (2027-01-01): T2S `EXPANDED` caps decoded tar streams at 32 MiB.
export const MAX_STATE_ITEMS_EXPANDED_BYTES = 32 * 1024 * 1024;
// STA-2092 / STA-2121 (2027-01-01): T2S `MEMBERS` caps physical tar headers at 1,024.
export const MAX_STATE_ITEMS_HEADERS = 1024;

const BINARY_CONTROL_BYTE = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/;
const USTAR_NAME_MAX_BYTES = 100;
const ITEMS_FOLDER = "items";
const MANIFEST_NAME = "artifact.json";
const STATE_ITEMS_SECTION = "state-items";
const REVISION_PATTERN = /^[0-9a-f]{64}$/;
const UUID_SCHEMA = z.guid();
const UNREADABLE_RECEIPT =
  "Could not read the saved receipt. Check the library and retry with the same request_id if needed.";

const stateItemsSaveReceiptSchema = z.looseObject({
  section: z.literal(STATE_ITEMS_SECTION),
  id: z.string(),
  revision: z.string().regex(REVISION_PATTERN),
});

/** Validated fixture file staged locally with immutable bytes and SHA-256 digest. */
export interface StagedStateItemFile {
  readonly name: string;
  readonly path: string;
  readonly bytes: number;
  readonly sha256: string;
  readonly file: Blob;
}

/** Root `artifact.json` shape packed into a manual state-items tar.gz archive. */
export interface StateItemsArchiveManifest {
  readonly schema_version: 1;
  readonly section: "state-items";
  readonly id: string;
  readonly privacy: { readonly redacted: true };
  readonly files: Readonly<Record<string, { readonly bytes: number; readonly sha256: string }>>;
}

/** Packed archive output ready to dispatch to `saveStateItems`. */
export interface BuiltStateItemsArchive {
  readonly archive: Blob;
  readonly manifest: StateItemsArchiveManifest;
  readonly compressedBytes: number;
  readonly expandedBytes: number;
}

/** Server receipt returned by `POST /refinement/eval-artifacts/state-items/{item_id}/save`. */
export type StateItemsSaveReceipt = z.infer<typeof stateItemsSaveReceiptSchema>;

/** Compute the lowercase hex SHA-256 digest of immutable bytes using Web Crypto. */
async function sha256Hex(bytes: Uint8Array<ArrayBuffer>): Promise<string> {
  if (!globalThis.crypto?.subtle) {
    throw new Error("This browser does not support SHA-256 hashing.");
  }
  const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** Extract the lowercase file suffix (e.g. `.csv`), or empty string when absent. */
function fileSuffix(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot).toLowerCase() : "";
}

/** Return an inline error message for an invalid manual state-item ID, or null when valid. */
export function validateStateItemId(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return "Enter an item ID.";
  if (trimmed.length > 96) return "Item ID must be 96 characters or fewer.";
  if (!STATE_ITEM_ID_PATTERN.test(trimmed)) {
    return "Item ID must start with a lowercase letter or digit and use only lowercase letters, digits, dots, underscores, or hyphens.";
  }
  return null;
}

/** Return an inline error for optional notes (`items/notes.txt`), or null when valid. */
export function validateStateItemNotes(notes: string, hasStagedNotesFile: boolean): string | null {
  if (notes.trim().length === 0) return null;
  if (hasStagedNotesFile) {
    return "Remove the staged notes.txt file or clear the notes box to avoid a notes.txt collision.";
  }
  if (BINARY_CONTROL_BYTE.test(notes)) {
    return "Notes contain unsupported control characters.";
  }
  const normalized = notes.startsWith("\uFEFF") ? notes.slice(1) : notes;
  if (normalized.startsWith("#!")) {
    return "Notes cannot start with #!.";
  }
  const byteLength = new TextEncoder().encode(notes).byteLength;
  if (byteLength > MAX_STATE_ITEM_TEXT_BYTES) {
    return `Notes exceed the ${formatBytes(MAX_STATE_ITEM_TEXT_BYTES)} limit for .txt fixtures.`;
  }
  return null;
}

/** Verify UTF-8 text fixture bytes against T2S size, binary, shebang and JSON rules. */
function checkTextFixtureBytes(name: string, suffix: string, bytes: Uint8Array<ArrayBuffer>): void {
  const limit = suffix === ".json" ? MAX_STATE_ITEM_JSON_BYTES : MAX_STATE_ITEM_TEXT_BYTES;
  if (bytes.byteLength > limit) {
    throw new Error(`${name} exceeds the ${formatBytes(limit)} limit for ${suffix} fixtures.`);
  }
  for (let index = 0; index < bytes.length; index += 1) {
    const byte = bytes[index]!;
    if (byte <= 0x08 || byte === 0x0b || byte === 0x0c || (byte >= 0x0e && byte <= 0x1f) || byte === 0x7f) {
      throw new Error(`${name} contains binary or control bytes and cannot be uploaded as a text fixture.`);
    }
  }
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    throw new Error(`${name} is not valid UTF-8 text.`);
  }
  const normalized = text.startsWith("\uFEFF") ? text.slice(1) : text;
  if (suffix === ".json") {
    try {
      JSON.parse(normalized);
    } catch {
      throw new Error(`${name} is not valid JSON.`);
    }
  } else if (normalized.startsWith("#!")) {
    throw new Error(`${name} starts with #! and cannot be uploaded as a manual fixture.`);
  }
}

/** Validate a dropped or picked fixture file and snapshot its immutable bytes and SHA-256. */
export async function validateAndStageStateItemFile(
  file: Pick<File, "name" | "size" | "arrayBuffer">,
): Promise<StagedStateItemFile> {
  const name = file.name;
  if (!name || name.includes("/") || name.includes("\\") || name === "." || name === "..") {
    throw new Error(`Unsafe filename "${name || "(empty)"}". Drop plain fixture files without folders or path traversal.`);
  }
  if (name.toLowerCase() === ".env" || name.toLowerCase().startsWith(".env.")) {
    throw new Error(`${name} is an environment file and cannot be uploaded.`);
  }
  if (!SAFE_STATE_ITEM_FILENAME.test(name)) {
    throw new Error(
      `${name} must start with an ASCII letter or digit and use only ASCII letters, digits, dots, underscores, or hyphens.`,
    );
  }
  const suffix = fileSuffix(name);
  if (!(ALLOWED_STATE_ITEM_SUFFIXES as readonly string[]).includes(suffix)) {
    throw new Error(`${name} has an unsupported file type. Use UTF-8 .json, .csv, .sql, or .txt files.`);
  }
  const path = `${ITEMS_FOLDER}/${name}`;
  if (new TextEncoder().encode(path).length > USTAR_NAME_MAX_BYTES) {
    throw new Error(`${name} is too long for an archive filename.`);
  }
  const limit = suffix === ".json" ? MAX_STATE_ITEM_JSON_BYTES : MAX_STATE_ITEM_TEXT_BYTES;
  if (file.size > limit) {
    throw new Error(`${name} exceeds the ${formatBytes(limit)} limit for ${suffix} fixtures.`);
  }
  const bytes = new Uint8Array(await file.arrayBuffer());
  checkTextFixtureBytes(name, suffix, bytes);
  const sha256 = await sha256Hex(bytes);
  return {
    name,
    path,
    bytes: bytes.byteLength,
    sha256,
    file: new Blob([bytes]),
  };
}

/** Package reviewed fixture files and optional notes into a `state-items` tar.gz archive. */
export async function buildStateItemsArchive(input: {
  readonly itemId: string;
  readonly files: readonly StagedStateItemFile[];
  readonly notes?: string;
  readonly reviewedRedacted: boolean;
}): Promise<BuiltStateItemsArchive> {
  const itemId = input.itemId.trim();
  const idError = validateStateItemId(itemId);
  if (idError) throw new Error(idError);
  if (!input.reviewedRedacted) {
    throw new Error("Confirm that all files were reviewed locally for secrets before saving.");
  }

  const seen = new Set<string>();
  const staged: StagedStateItemFile[] = [];
  for (const item of input.files) {
    const folded = item.name.toLowerCase();
    if (seen.has(folded)) {
      throw new Error(`Duplicate filename "${item.name}" (names are matched case-insensitively).`);
    }
    seen.add(folded);
    staged.push(item);
  }

  const rawNotes = input.notes ?? "";
  const notesError = validateStateItemNotes(rawNotes, seen.has(STATE_ITEM_NOTES_FILENAME));
  if (notesError) throw new Error(notesError);
  if (rawNotes.trim().length > 0) {
    const encoded = new TextEncoder().encode(rawNotes);
    const noteBytes = new Uint8Array(encoded.buffer.slice(encoded.byteOffset, encoded.byteOffset + encoded.byteLength));
    checkTextFixtureBytes(STATE_ITEM_NOTES_FILENAME, ".txt", noteBytes);
    const noteSha = await sha256Hex(noteBytes);
    staged.push({
      name: STATE_ITEM_NOTES_FILENAME,
      path: `${ITEMS_FOLDER}/${STATE_ITEM_NOTES_FILENAME}`,
      bytes: noteBytes.byteLength,
      sha256: noteSha,
      file: new Blob([noteBytes]),
    });
  }

  if (staged.length === 0) {
    throw new Error("Add at least one UTF-8 .json, .csv, .sql, or .txt file or enter notes.");
  }

  staged.sort((left, right) => (left.path < right.path ? -1 : left.path > right.path ? 1 : 0));

  const filesMap: Record<string, { readonly bytes: number; readonly sha256: string }> = {};
  for (const item of staged) {
    filesMap[item.path] = { bytes: item.bytes, sha256: item.sha256 };
  }
  const manifest: StateItemsArchiveManifest = {
    schema_version: 1,
    section: STATE_ITEMS_SECTION,
    id: itemId,
    privacy: { redacted: true },
    files: filesMap,
  };
  const manifestBytes = new TextEncoder().encode(`${JSON.stringify(manifest, null, 2)}\n`);
  if (manifestBytes.byteLength > MAX_STATE_ITEM_JSON_BYTES) {
    throw new Error("Archive manifest exceeds the 1 MiB limit.");
  }

  const entries: TarGzEntry[] = [
    { path: MANIFEST_NAME, file: new Blob([manifestBytes]) },
    ...staged.map((item) => ({ path: item.path, file: item.file })),
  ];
  if (entries.length > MAX_STATE_ITEMS_HEADERS) {
    throw new Error(`Archive exceeds the ${MAX_STATE_ITEMS_HEADERS} file header limit.`);
  }
  const expandedBytes = tarUncompressedBytes(entries.map((entry) => entry.file.size));
  if (expandedBytes > MAX_STATE_ITEMS_EXPANDED_BYTES) {
    throw new Error(`Uncompressed archive exceeds the ${formatBytes(MAX_STATE_ITEMS_EXPANDED_BYTES)} limit.`);
  }

  const archive = await packTarGz(entries, { executableShebangs: false });
  if (archive.size > MAX_STATE_ITEMS_COMPRESSED_BYTES) {
    throw new Error(`Compressed archive exceeds the ${formatBytes(MAX_STATE_ITEMS_COMPRESSED_BYTES)} limit.`);
  }
  return { archive, manifest, compressedBytes: archive.size, expandedBytes };
}

/** Upload a gzipped `state-items` archive, keeping `request_id` for safe exact retries. */
export async function saveStateItems(
  itemId: string,
  requestId: string,
  archiveBytes: Blob,
  signal?: AbortSignal,
): Promise<StateItemsSaveReceipt> {
  const checkedId = itemId.trim();
  const idError = validateStateItemId(checkedId);
  if (idError) throw new Error(idError);
  const checkedRequestId = UUID_SCHEMA.parse(requestId);
  if (archiveBytes.size > MAX_STATE_ITEMS_COMPRESSED_BYTES) {
    throw new Error(`Compressed archive exceeds the ${formatBytes(MAX_STATE_ITEMS_COMPRESSED_BYTES)} limit.`);
  }
  const response = await fetch(
    `${API_BASE_URL}/refinement/eval-artifacts/state-items/${encodeURIComponent(checkedId)}/save?request_id=${encodeURIComponent(checkedRequestId)}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/gzip" },
      body: archiveBytes,
      signal,
    },
  );
  const payload: unknown = await response.json().catch((error: unknown) => {
    if (error && typeof error === "object" && "name" in error && error.name === "AbortError") throw error;
    return null;
  });
  if (!response.ok) {
    throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  }
  const parsed = stateItemsSaveReceiptSchema.safeParse(payload);
  if (parsed.success && parsed.data.id === checkedId) return parsed.data;
  throw new DatasetRequestError(UNREADABLE_RECEIPT, response.status);
}
