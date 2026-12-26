/** Leading or trailing whitespace matching Python's `str.strip()` (`clean_lane` in `workflow_names.py`). */
const EDGE_WHITESPACE = /^[\p{White_Space}\u001c-\u001f]+|[\p{White_Space}\u001c-\u001f]+$/gu;

/** Strip Python-equivalent edge whitespace while preserving U+FEFF, percent sequences, spaces and symbols. */
export function trimLane(raw: string): string {
  return raw.replace(EDGE_WHITESPACE, "");
}

/** Resolve `?lane=` on the standalone settings route to workflow scope, a canonical lane, or invalid. */
export function resolveSettingsLane(
  lane: string | string[] | undefined,
): { valid: true; lane: string | undefined } | { valid: false } {
  if (lane === undefined || lane === "") return { valid: true, lane: undefined };
  if (Array.isArray(lane)) return { valid: false };
  const canonical = trimLane(lane);
  return canonical ? { valid: true, lane: canonical } : { valid: false };
}

/** Decode a URL path lane segment once and trim edge whitespace; null when empty after trimming. */
export function resolvePathLane(raw: string): string | null {
  let decoded = raw;
  try {
    decoded = decodeURIComponent(raw);
  } catch {
    decoded = raw;
  }
  const canonical = trimLane(decoded);
  return canonical || null;
}
