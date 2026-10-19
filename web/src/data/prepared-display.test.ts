import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { preparedChunksQuery, preparedDisplayQuery, trajectoryFromDisplay, trimPreparedDisplayCache, type DisplayChunkPage, type PreparedDisplay } from "./prepared-display";

const display: PreparedDisplay = {
  state: "ready", revision: "revision-a", chunk_count: 3, total_bytes: 100, reason: null,
  metadata: { schema_version: "ATIF-v1.5", agent: { name: "codex" }, session_id: "session", final_metrics: { total_steps: 2 }, step_count: 2 },
};
const firstStep = { step_id: 1, source: "user", message: "request" };
const secondStep = { step_id: 2, source: "agent", message: "a complete answer" };

/** Build production-shaped per-step fragments for paging regressions. */
function page(content: string, index: number, stepIndex: number, partIndex = 0, partCount = 1): DisplayChunkPage {
  return { state: "ready", revision: "revision-a", chunks: [{ chunk_index: index, step_index: stepIndex, part_index: partIndex, part_count: partCount, content }], next_offset: index + 1 };
}

afterEach(() => vi.unstubAllGlobals());

describe("prepared trajectory reads", () => {
  it("renders complete earlier steps while a large next step is still arriving", () => {
    const text = JSON.stringify(secondStep);
    const pages = [page(JSON.stringify(firstStep), 0, 0), page(text.slice(0, 20), 1, 1, 0, 2)];
    expect(trajectoryFromDisplay(display, pages)?.steps).toEqual([firstStep]);
    const complete = trajectoryFromDisplay(display, [...pages, { ...page(text.slice(20), 2, 1, 1, 2), next_offset: null }]);
    expect(complete?.steps).toEqual([firstStep, secondStep]);
    expect(complete?.session_id).toBe("session");
    expect(complete?.final_metrics).toEqual({ total_steps: 2 });
  });

  it("rejects reordered fragments instead of silently skipping evidence", () => {
    expect(() => trajectoryFromDisplay(display, [page(JSON.stringify(secondStep), 1, 1)])).toThrow("order");
  });

  it("keeps root, step scope, user and revision in the shared query identity", () => {
    const root = preparedChunksQuery("trial", "alice", "agent/trajectory.json", "a");
    const step = preparedChunksQuery("trial", "alice", "steps/one/agent/trajectory.json", "a");
    expect(root.queryKey).not.toEqual(step.queryKey);
    expect(root.queryKey).not.toEqual(preparedChunksQuery("trial", "bob", "agent/trajectory.json", "a").queryKey);
    expect(root.queryKey).not.toEqual(preparedChunksQuery("trial", "alice", "agent/trajectory.json", "b").queryKey);
    expect(preparedDisplayQuery("trial", "alice").queryKey).toEqual(preparedDisplayQuery("trial", "alice").queryKey);
  });

  it("rejects stale revisions and oversized UTF8 fragments", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(Response.json({ ...page("{}", 0, 0), revision: "revision-b" }))
      .mockResolvedValueOnce(Response.json(page("🔥".repeat(32769), 0, 0)));
    vi.stubGlobal("fetch", fetch);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await expect(client.fetchInfiniteQuery(preparedChunksQuery("trial", "alice", "agent/trajectory.json", "revision-a"))).rejects.toThrow("revision changed");
    await expect(client.fetchInfiniteQuery(preparedChunksQuery("trial", "alice", "agent/trajectory.json", "revision-a"))).rejects.toThrow("size");
    client.clear();
  });

  it("discards another identity and bounds retained inactive query entries", () => {
    const client = new QueryClient();
    client.setQueryData(preparedDisplayQuery("private-trial", "alice").queryKey, display);
    for (let index = 0; index < 40; index += 1) client.setQueryData(preparedDisplayQuery(`trial-${index}`, "bob").queryKey, display);
    trimPreparedDisplayCache(client, "bob");
    expect(client.getQueryData(preparedDisplayQuery("private-trial", "alice").queryKey)).toBeUndefined();
    expect(client.getQueryCache().findAll({ queryKey: ["prepared-display", "bob"] })).toHaveLength(32);
    client.clear();
  });
});
