import { CACHE_BYTES } from "./protocol";

export type CacheMeta = { key: string; bytes: number; accessed: number };

/** Choose LRU victims without loading response payloads or exceeding the origin's available quota. */
export function eviction(metadata: CacheMeta[], key: string, bytes: number, estimate?: StorageEstimate): string[] | null {
  const used = metadata.reduce((total, item) => total + item.bytes, 0);
  const budget = estimate?.quota === undefined ? CACHE_BYTES : Math.min(CACHE_BYTES,
    Math.max(0, used + (estimate.quota - (estimate.usage ?? 0)) * 0.8));
  if (bytes > budget) return null;
  let size = used - (metadata.find((item) => item.key === key)?.bytes ?? 0) + bytes;
  const victims: string[] = [];
  for (const item of [...metadata].sort((a, b) => a.accessed - b.accessed)) {
    if (size <= budget) break;
    if (item.key === key) continue;
    victims.push(item.key);
    size -= item.bytes;
  }
  return victims;
}
