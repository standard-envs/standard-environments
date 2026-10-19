export const MAX_REQUEST_BYTES = 262144;

/** Read at most 256 KiB and cancel the producer as soon as the limit is exceeded. */
export async function readRequestBody(request: Request): Promise<string | null> {
  if (!request.body) return '';
  const reader = request.body.getReader();
  try {
    if (Number(request.headers.get('content-length')) > MAX_REQUEST_BYTES) {
      await reader.cancel();
      return null;
    }
    const chunks: Uint8Array[] = [];
    let size = 0;
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_REQUEST_BYTES) {
        await reader.cancel();
        return null;
      }
      chunks.push(value);
    }
    const body = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) {body.set(chunk, offset); offset += chunk.byteLength;}
    return new TextDecoder().decode(body);
  } finally {
    reader.releaseLock();
  }
}
