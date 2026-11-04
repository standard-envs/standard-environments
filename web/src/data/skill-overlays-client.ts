/** Skill overlays: skill folders a run injects in place of a task image's own,
 *  so edited prompts run before they are committed. */
import { z } from "zod";

import { ApiRequestError, requestErrorDetail } from "./client";
import { runSkillOverlayWireSchema } from "./run-skill-overlay";

import { API_BASE_URL } from "@/lib/api-base";

/** Harbor injects a folder only when it holds this file. */
export const SKILL_FILE = "SKILL.md";
/** Mirrors `ge_core.bundle.MAX_SKILL_OVERLAY_BYTES`, the server's cap on an overlay. */
const MAX_SKILL_OVERLAY_BYTES = 64 * 1024 * 1024;
const OVER_LIMIT = "The skill folders are over the 64 MiB upload limit.";
/** One plain folder name, as `ge_core.bundle.is_skill_folder` accepts it. */
const SKILL_FOLDER = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

export interface SkillOverlay {
  readonly overlayId: string;
  readonly label: string | null;
  readonly folders: readonly string[];
  readonly fileCount: number;
  readonly manifestDigest: string;
  readonly createdAt: string;
}

const skillOverlayWireSchema = runSkillOverlayWireSchema.extend({
  file_count: z.number().int().positive(),
  created_at: z.string().datetime({ offset: true }),
});

/** A stored overlay in the client's camelCase shape. */
function overlayFromWire(
  wire: z.infer<typeof skillOverlayWireSchema>,
): SkillOverlay {
  return {
    overlayId: wire.overlay_id,
    label: wire.label,
    folders: wire.folders,
    fileCount: wire.file_count,
    manifestDigest: wire.manifest_digest,
    createdAt: wire.created_at,
  };
}

/** The caller's overlays, newest first. */
export async function fetchSkillOverlays(
  signal?: AbortSignal,
): Promise<readonly SkillOverlay[]> {
  const response = await fetch(`${API_BASE_URL}/skill-overlays`, { signal });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Skill overlay"),
      response.status,
    );
  }
  return z.array(skillOverlayWireSchema).parse(payload).map(overlayFromWire);
}

export interface PickedFile {
  /** The path under the picked folder, the folder's own name first. */
  readonly path: string;
  readonly file: Blob;
}

/** The picked folder's skill folders (or the folder itself when it holds a SKILL.md),
 *  minus hidden files and compiled Python, as `se skills push` packs them. */
export function skillOverlayFiles(
  picked: readonly PickedFile[],
): readonly PickedFile[] {
  const relative = picked.map(({ path, file }) => ({
    parts: path.split("/").slice(1),
    root: path.split("/")[0] ?? "",
    file,
  }));
  const single = relative.some(
    ({ parts }) => parts.length === 1 && parts[0] === SKILL_FILE,
  );
  const kept = relative
    .map(({ parts, root, file }) => ({
      parts: single ? [root, ...parts] : parts,
      file,
    }))
    .filter(
      ({ parts }) =>
        parts.length > 1 &&
        !parts.some((part) => part.startsWith(".") || part === "__pycache__") &&
        !parts[parts.length - 1]!.endsWith(".pyc"),
    );
  const folders = new Set(kept.map(({ parts }) => parts[0]!));
  const unnamed = [...folders].filter(
    (folder) => !SKILL_FOLDER.test(folder) || folder.includes(".."),
  );
  if (unnamed.length > 0)
    throw new Error(`Not a skill folder name: ${unnamed.sort().join(", ")}`);
  const missing = [...folders].filter(
    (folder) =>
      !kept.some(
        ({ parts }) =>
          parts.length === 2 && parts[0] === folder && parts[1] === SKILL_FILE,
      ),
  );
  if (folders.size === 0)
    throw new Error(`The folder holds no skill folder with a ${SKILL_FILE}.`);
  if (missing.length > 0)
    throw new Error(`No ${SKILL_FILE} in: ${missing.sort().join(", ")}`);
  if (kept.reduce((total, { file }) => total + file.size, 0) > MAX_SKILL_OVERLAY_BYTES)
    throw new Error(OVER_LIMIT);
  return (
    kept
      .map(({ parts, file }) => ({ path: parts.join("/"), file }))
      // Code-point order, as the server's `sorted` lists them.
      .sort((left, right) =>
        left.path < right.path ? -1 : left.path > right.path ? 1 : 0,
      )
  );
}

const BLOCK = 512;

/** Write *text* into *header* at *offset*, at most *length* bytes. */
function put(header: Uint8Array, offset: number, length: number, text: string) {
  header.set(new TextEncoder().encode(text).subarray(0, length), offset);
}

/** A ustar header for a regular file; a long path is split into prefix and name. */
function tarHeader(path: string, size: number, executable: boolean): Uint8Array<ArrayBuffer> {
  const bytes = new TextEncoder().encode(path);
  let prefix = "";
  let name = path;
  if (bytes.length > 100) {
    const cut = path.lastIndexOf("/", path.length - 1);
    prefix = path.slice(0, cut);
    name = path.slice(cut + 1);
    if (
      new TextEncoder().encode(name).length > 100 ||
      new TextEncoder().encode(prefix).length > 155
    ) {
      throw new Error(`${path} is too long to upload.`);
    }
  }
  const header = new Uint8Array(BLOCK);
  put(header, 0, 100, name);
  put(header, 100, 8, executable ? "0000755\0" : "0000644\0");
  put(header, 108, 8, "0000000\0");
  put(header, 116, 8, "0000000\0");
  put(header, 124, 12, `${size.toString(8).padStart(11, "0")}\0`);
  put(header, 136, 12, "00000000000\0");
  put(header, 148, 8, "        ");
  put(header, 156, 1, "0");
  put(header, 257, 6, "ustar\0");
  put(header, 263, 2, "00");
  put(header, 345, 155, prefix);
  const sum = header.reduce((total, byte) => total + byte, 0);
  put(header, 148, 8, `${sum.toString(8).padStart(6, "0")}\0 `);
  return header;
}

/** The files packed as a `.tar.gz`, in the given order; a browser cannot read file
 *  modes, so a file starting with `#!` is marked executable, as a skill script would be. */
export async function packTarGz(files: readonly PickedFile[]): Promise<Blob> {
  const parts: BlobPart[] = [];
  for (const { path, file } of files) {
    const executable = (await file.slice(0, 2).text()) === "#!";
    parts.push(tarHeader(path, file.size, executable), file);
    const padding = (BLOCK - (file.size % BLOCK)) % BLOCK;
    if (padding) parts.push(new Uint8Array(padding));
  }
  parts.push(new Uint8Array(BLOCK * 2));
  const gzip = new Blob(parts)
    .stream()
    .pipeThrough(new CompressionStream("gzip"));
  return new Response(gzip).blob();
}

/** Pack the picked folder's skill folders and store them as an overlay. */
export async function uploadSkillOverlay(input: {
  readonly picked: readonly PickedFile[];
  readonly label?: string;
}): Promise<SkillOverlay> {
  const body = await packTarGz(skillOverlayFiles(input.picked));
  // Headers and padding can take a packed body past the cap its files fit under.
  if (body.size > MAX_SKILL_OVERLAY_BYTES) throw new Error(OVER_LIMIT);
  const query = input.label ? `?label=${encodeURIComponent(input.label)}` : "";
  const response = await fetch(`${API_BASE_URL}/skill-overlays${query}`, {
    method: "POST",
    headers: { "content-type": "application/gzip" },
    body,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Skill overlay"),
      response.status,
    );
  }
  return overlayFromWire(skillOverlayWireSchema.parse(payload));
}
