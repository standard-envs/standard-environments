/** The most an unauthenticated route buffers before it can authenticate a body (OWASP's denial-of-service guidance). */
export const MAX_BODY_BYTES = 256 * 1024;

/** 2026-12-05 #3470 review: GitHub caps a delivery at 25 MB and pushes can carry 2,048 commits, so the repo relay takes the platform cap, not the shared 256 KiB. */
export const MAX_GITHUB_WEBHOOK_BYTES = 25 * 1024 * 1024;

/** Mirrors MAX_LIVE_STREAM_BYTES in packages/ge-core/src/ge_core/live_trajectory.py: one live batch's cap. */
export const MAX_LIVE_BATCH_BYTES = 64 * 1024 * 1024;

/** A request's bytes, or null once they pass *limit* (a declared length is refused unread); no body reads as empty. */
export async function readBoundedBody(request: Request, limit = MAX_BODY_BYTES): Promise<Uint8Array | null> {
  if (Number(request.headers.get("content-length")) > limit) return null;
  const reader = request.body?.getReader();
  if (!reader) return new Uint8Array();
  const parts: Uint8Array[] = [];
  let bytes = 0;
  try {
    while (true) {
      const part = await reader.read();
      if (part.done) break;
      bytes += part.value.byteLength;
      if (bytes > limit) {
        await reader.cancel();
        return null;
      }
      parts.push(part.value);
    }
  } finally {
    reader.releaseLock();
  }
  const body = new Uint8Array(bytes);
  let offset = 0;
  for (const part of parts) { body.set(part, offset); offset += part.byteLength; }
  return body;
}
