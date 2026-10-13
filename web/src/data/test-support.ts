import type { CorpusTask } from "@/data/dataset-client";

/**
 * The bridge origin every data client resolves to in both identity backends
 * (ticket 403) -- tests assert against this instead of repeating the string.
 */
export const API_BASE = "/api/ge";
export const apiUrl = (path: string): string => `${API_BASE}${path}`;

/** The private copy `POST /forks` returns for `taskId`, as `corpusTaskFromWire` maps it. */
export function forkedCopy(id: string): CorpusTask {
  return {
    id,
    org: "dev-contributor",
    name: "widget-fork",
    title: "Widget",
    domain: null,
    category: null,
    difficulty: null,
    state: "accepted",
    version: 1,
    digest: `sha256:${"f".repeat(64)}`,
    tags: [],
    appSlugs: [],
    createdAt: "2026-10-13T12:00:00Z",
    provenance: "contributed",
    primaryDomainKey: null,
    primaryCapabilityKey: null,
    visibility: "private",
  };
}
