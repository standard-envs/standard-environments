/** Versioned browser-only benchmark cache messages. */
export const CACHE_BYTES = 500_000_000;
export const FRESH_MS = 30_000;
export type CacheEntry = { key: string; value: unknown; updatedAt: number; epoch: number };
export type WireResponse = { body: string; status: number; statusText: string; headers: [string, string][] };
export type CacheCommand = {
  id: number; scope: string; operation: "open" | "get" | "put" | "delete" | "clear" | "synchronize" | "logout" | "fetch";
  key?: string; entry?: CacheEntry; epoch?: number; url?: string;
  /** The page that asked for a fetch, so the API log names it and not the worker script. */
  referrer?: string;
};
export type CacheReply = { id: number; value?: unknown; error?: string };

/** Only read models for benchmark browsing may enter persistent storage. */
export function cacheableKey(key: readonly unknown[]): boolean {
  // Model-group reads stay in memory so their owner signals do not clear Standard browsing snapshots.
  if (key.includes("model-groups")) return false;
  if (key[0] === "datasets") return true;
  if (key[0] !== "custom-benchmarks") return false;
  return key[2] === "list" || key.length === 3 ||
    (key[3] === "leaderboard" && !key.includes("groups") && !key.includes("settings"));
}

/** Limit worker requests to same-origin benchmark GET routes. */
export function benchmarkRead(path: string): boolean {
  return /^\/datasets(?:\?|$)/.test(path) ||
    /^\/datasets\/[^/?]+(?:\?|$)/.test(path) ||
    /^\/datasets\/[^/?]+\/leaderboard(?:\/snapshot)?(?:\?|$)/.test(path) ||
    /^\/custom-benchmarks(?:\?|$)/.test(path) ||
    /^\/custom-benchmarks\/(?!taxonomy(?:\?|$)|match(?:\?|$))[^/?]+(?:\?|$)/.test(path) ||
    /^\/custom-benchmarks\/[^/?]+\/leaderboard(?:\/groups\/summary)?(?:\?|$)/.test(path);
}

/** Metadata reads do not consume the expensive score-aggregation slot. */
export function leaderboardRead(url: string): boolean {
  return /\/leaderboard(?:\/snapshot)?(?:\?|$)/.test(url);
}
