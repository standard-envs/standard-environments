// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { POST } from "./route";

const token = "Bearer header.payload.signature";
const resources = [{ kind: "task", id: "00000000-0000-4000-8000-000000000001" }];
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards only the scoped bearer and resource IDs without a WorkOS session", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: resources, epoch: 1 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token, Cookie: "wos-session=secret", "X-GE-Role": "admin" }, body: JSON.stringify({ resources }) }));
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({ method: "POST", headers: { Authorization: token, "Content-Type": "application/json" }, body: JSON.stringify({ resources }) }));
});

it("forwards every resource kind the Zero handler asks Python about: analyses and Analyze boards too", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const asked = [{ kind: "analysis", id: resources[0].id }, { kind: "analyze_board", id: resources[0].id }];
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: asked, epoch: 1 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body: JSON.stringify({ resources: asked }) }));
  expect(response.status).toBe(200);
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({ body: JSON.stringify({ resources: asked }) }));
});

it("rejects unauthenticated requests and bounds bytes and resource counts before forwarding", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  expect((await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", body: "{}" }))).status).toBe(401);
  for (const [body, status] of [[JSON.stringify({ resources: Array(101).fill(resources[0]) }), 400], ["x".repeat(262145), 413]] as const) {
    expect((await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body }))).status).toBe(status);
  }
  expect(fetch).not.toHaveBeenCalled();
});

it("passes the production Zero transform through the bridge with a bounded comparison selection", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const { comparisonRequestKey } = await import("../../../../../../services/zero/src/comparison");
  const benchmarkId = resources[0].id;
  const args = { benchmarkId };
  const key = comparisonRequestKey(args);
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: [], epoch: 1,
    comparisons: [{ request_key: key, snapshot_id: benchmarkId }] }));
  vi.stubGlobal("fetch", fetch);
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST",
    headers: { Authorization: token }, body: JSON.stringify(["transform", [{ id: "q1", name: "comparisons.page", args: [args] }]]) }),
  "https://app.example/api/zero/authorize", async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  expect((await response.json()).queries[0].ast.table).toBe("comparison_reads");
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
    headers: { Authorization: token, "Content-Type": "application/json" },
    body: JSON.stringify({ resources: [], comparisons: [{ benchmarkId, groupId: null, partitionId: null, revision: null, offset: 0 }] }),
  }));
});

/** The pinned Zero image forwards `candidateIds: null` on every comparison; the route drops it. */
it("drops the retired candidateIds an older Zero image still forwards", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(/** Authorize nothing, as an empty grant does. */ async () => Response.json({ user_id: "alice", allowed: [], epoch: 1, comparisons: [] }));
  vi.stubGlobal("fetch", fetch);
  const benchmarkId = resources[0].id;
  const legacy = { benchmarkId, groupId: null, partitionId: null, revision: null, offset: 0, candidateIds: null };
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body: JSON.stringify({ resources: [], comparisons: [legacy] }) }));
  expect(response.status).toBe(200);
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
    body: JSON.stringify({ resources: [], comparisons: [{ benchmarkId, groupId: null, partitionId: null, revision: null, offset: 0 }] }),
  }));
});

it("rejects every malformed comparison request without forwarding a partial authorization", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const selection = { benchmarkId: resources[0].id };
  const escaped = "\u0001".repeat(256);
  for (const body of [
    { resources, comparisons: Array(9).fill(selection) },
    { resources, comparisons: [selection, { benchmarkId: "invalid" }] },
    { resources, comparisons: [{ ...selection, partitionId: escaped, revision: escaped }] },
    { resources, comparisons: [{ ...selection, role: "admin" }] },
    { resources, comparisons: [selection], user_id: "admin" },
  ]) {
    expect((await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body: JSON.stringify(body) }))).status).toBe(400);
  }
  expect(fetch).not.toHaveBeenCalled();
});
