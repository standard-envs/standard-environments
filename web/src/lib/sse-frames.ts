const encoder = new TextEncoder();

/** Default frame bound: no practical limit so steps are never truncated. */
export const DEFAULT_MAX_SSE_FRAME_BYTES = Number.MAX_SAFE_INTEGER;

/** Parsed SSE field values from one blank-line-delimited event block. */
export interface RawSseFrame {
  readonly eventName: string;
  readonly eventId?: string;
  readonly data: readonly string[];
}

/** Options controlling incremental SSE frame decoding and error mapping. */
export interface ConsumeSseFramesOptions<T> {
  readonly body: ReadableStream<Uint8Array>;
  readonly onEvent: (event: T) => void | Promise<void>;
  readonly parseFrame: (lines: readonly string[], cursor: number) => T;
  readonly isTerminal?: (event: T) => boolean;
  readonly nextCursor?: (event: T, cursor: number) => number;
  readonly initialCursor?: number;
  readonly maxFrameBytes?: number;
  readonly signal?: AbortSignal;
  readonly protocolError: () => Error;
  readonly transportError: () => Error;
  readonly isStreamError: (error: unknown) => boolean;
}

/** Split raw SSE lines into event name, optional id, and data lines. */
export function parseSseLines(lines: readonly string[]): RawSseFrame | null {
  let eventName: string | undefined;
  let eventId: string | undefined;
  const data: string[] = [];
  for (const line of lines) {
    const separator = line.indexOf(":");
    const field = separator < 0 ? line : line.slice(0, separator);
    const raw = separator < 0 ? "" : line.slice(separator + 1);
    const value = raw.startsWith(" ") ? raw.slice(1) : raw;
    if (field === "event") eventName = value;
    else if (field === "id") eventId = value;
    else if (field === "data") data.push(value);
  }
  if (!eventName || data.length === 0) return null;
  return eventId === undefined ? { eventName, data } : { eventName, eventId, data };
}

/** Consume one SSE response body with linear buffering and backpressure. */
export async function consumeSseFrames<T>(
  options: ConsumeSseFramesOptions<T>,
): Promise<void> {
  const {
    body,
    onEvent,
    parseFrame,
    isTerminal = () => false,
    nextCursor = (_event, current) => current,
    initialCursor = 0,
    maxFrameBytes = DEFAULT_MAX_SSE_FRAME_BYTES,
    signal,
    protocolError,
    transportError,
  } = options;
  if (!Number.isSafeInteger(maxFrameBytes) || maxFrameBytes < 1) throw protocolError();
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  // Join only when a chunk carries "\n" so one oversize line stays O(n).
  let parts: string[] = [];
  let pendingBytes = 0;
  let frame: string[] = [];
  let frameBytes = 0;
  let cursor = initialCursor;

  /** Process one line and dispatch the completed frame on a blank line. */
  const acceptLine = async (rawLine: string, lineBytes: number): Promise<boolean> => {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line === "") {
      if (frame.length > 0) {
        const event = parseFrame(frame, cursor);
        cursor = nextCursor(event, cursor);
        await onEvent(event);
        if (isTerminal(event)) return true;
      }
      frame = [];
      frameBytes = 0;
      return false;
    }
    frameBytes += lineBytes;
    if (frameBytes > maxFrameBytes) throw protocolError();
    if (line.startsWith(":")) return false;
    frame.push(line);
    return false;
  };

  /** Dispatch every complete line in *joined* and return any incomplete tail. */
  const flushLines = async (
    joined: string,
  ): Promise<{ terminal: boolean; tail: string }> => {
    let text = joined;
    let boundary = text.indexOf("\n");
    while (boundary >= 0) {
      const rawLine = text.slice(0, boundary);
      const lineBytes = encoder.encode(rawLine).byteLength + 1;
      pendingBytes -= lineBytes;
      if (await acceptLine(rawLine, lineBytes)) return { terminal: true, tail: "" };
      text = text.slice(boundary + 1);
      boundary = text.indexOf("\n");
    }
    return { terminal: false, tail: text };
  };

  try {
    while (true) {
      let read: ReadableStreamReadResult<Uint8Array>;
      try {
        read = await reader.read();
      } catch (error) {
        if (signal?.aborted) throw error;
        throw transportError();
      }
      const { done, value } = read;
      if (done) break;
      pendingBytes += value.byteLength;
      let chunk: string;
      try {
        chunk = decoder.decode(value, { stream: true });
      } catch {
        throw protocolError();
      }
      parts.push(chunk);
      if (chunk.indexOf("\n") >= 0) {
        const joined = parts.join("");
        parts = [];
        const result = await flushLines(joined);
        if (result.terminal) {
          try {
            await reader.cancel();
          } catch {
            // A terminal event stands even if socket cleanup fails.
          }
          return;
        }
        if (result.tail) parts.push(result.tail);
      }
      if (frameBytes + pendingBytes > maxFrameBytes) throw protocolError();
    }
    try {
      parts.push(decoder.decode());
    } catch {
      throw protocolError();
    }
    throw transportError();
  } catch (error) {
    try {
      await reader.cancel();
    } catch {
      // Transport already failed; cancellation is best-effort cleanup.
    }
    throw error;
  } finally {
    reader.releaseLock();
  }
}
