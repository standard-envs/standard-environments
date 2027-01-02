import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";

/** Request sent to the streaming SHA-256 worker. */
export type HashWorkerRequest =
  | { readonly type: "hash"; readonly id: number; readonly file: Blob }
  | { readonly type: "abort"; readonly id: number };

/** Progress or terminal response posted back by the streaming SHA-256 worker. */
export type HashWorkerResponse =
  | { readonly type: "progress"; readonly id: number; readonly bytesRead: number; readonly totalBytes: number }
  | { readonly type: "done"; readonly id: number; readonly bytes: number; readonly sha256: string }
  | { readonly type: "error"; readonly id: number; readonly message: string };

interface WorkerScope {
  postMessage(message: HashWorkerResponse): void;
  addEventListener(type: "message", listener: (event: MessageEvent<HashWorkerRequest>) => void): void;
}

// STA-2135 (2027-01-02): coalesce worker progress messages to 1 MiB steps to prevent UI render starvation on multi-GB packs.
const PROGRESS_STEP_BYTES = 1024 * 1024;
const activeReaders = new Map<number, ReadableStreamDefaultReader<Uint8Array>>();

/** Stream one Blob chunk by chunk through incremental SHA-256 without buffering the file. */
async function hashRequest(scope: WorkerScope, id: number, file: Blob): Promise<void> {
  const reader = file.stream().getReader();
  activeReaders.set(id, reader);
  const hasher = sha256.create();
  let bytesRead = 0;
  let lastReported = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value && value.byteLength > 0) {
        hasher.update(value);
        bytesRead += value.byteLength;
        if (bytesRead - lastReported >= PROGRESS_STEP_BYTES || bytesRead >= file.size) {
          lastReported = bytesRead;
          scope.postMessage({ type: "progress", id, bytesRead, totalBytes: file.size });
        }
      }
    }
    scope.postMessage({ type: "done", id, bytes: bytesRead, sha256: bytesToHex(hasher.digest()) });
  } catch (cause) {
    const message = cause instanceof Error ? cause.message : "Could not hash file.";
    scope.postMessage({ type: "error", id, message });
  } finally {
    activeReaders.delete(id);
    try {
      reader.releaseLock();
    } catch {
      // Lock may already be released after cancellation.
    }
  }
}

const workerScope = globalThis as unknown as WorkerScope;

workerScope.addEventListener("message", (event: MessageEvent<HashWorkerRequest>) => {
  const data = event.data;
  if (data.type === "abort") {
    const reader = activeReaders.get(data.id);
    if (reader) void reader.cancel("Aborted");
    return;
  }
  void hashRequest(workerScope, data.id, data.file);
});
