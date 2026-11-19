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

it("passes the production Zero transform through the bridge with a bounded stored-page selection", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const benchmarkId = resources[0].id;
  const args = { benchmarkId };
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: [],
    pages: [{ benchmarkId, groupId: null, partitionId: null, page_id: benchmarkId }] }));
  vi.stubGlobal("fetch", fetch);
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST",
    headers: { Authorization: token }, body: JSON.stringify(["transform", [{ id: "q1", name: "leaderboards.page", args: [args] }]]) }),
  "https://app.example/api/zero/authorize", async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  expect((await response.json()).queries[0].ast.table).toBe("analyze_group_stats");
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
    headers: { Authorization: token, "Content-Type": "application/json" },
    body: JSON.stringify({ resources: [], pages: [{ benchmarkId, groupId: null, partitionId: null }] }),
  }));
});

it.each([
  ["benchmark", { benchmarkId: resources[0].id, groupId: null, partitionId: null }],
  ["dataset", { datasetId: resources[0].id, groupId: resources[0].id, partitionId: null }],
  ["benchmark model", { settingsId: resources[0].id, owner: "benchmark" as const }],
  ["dataset model", { settingsId: resources[0].id, owner: "dataset" as const }],
] as const)("passes %s evidence authorization through the production bridge", async (_kind, page) => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const pageId = "00000000-0000-4000-8000-000000000002";
  const boardId = "00000000-0000-4000-8000-000000000003";
  const part = JSON.stringify(["pageEvidence", pageId, "row"]);
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: [], pages: [{...page, page_id: pageId, board_id: boardId}] }));
  vi.stubGlobal("fetch", fetch);
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify(["transform", [{ id: "q1", name: "leaderboards.evidence", args: [{page, pageId, boardId, part}] }]]) }),
  "https://app.example/api/zero/authorize", async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  expect((await response.json()).queries[0].ast.table).toBe("analyze_board_parts");
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
    body: JSON.stringify({resources: [], pages: [{...page, includeBoard: true}]}),
  }));
});

it("rejects includeBoard inside a Zero evidence query rather than widening its selection", async () => {
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const pageId = "00000000-0000-4000-8000-000000000002";
  const boardId = "00000000-0000-4000-8000-000000000003";
  const page = {benchmarkId: resources[0].id, groupId: null, partitionId: null, includeBoard: true};
  const fetch = vi.fn();
  const response = await handleRequest(new Request("https://zero.example/query", {method: "POST", headers: {Authorization: token},
    body: JSON.stringify(["transform", [{id: "q1", name: "leaderboards.evidence", args: [{page, pageId, boardId, part: JSON.stringify(["pageEvidence", pageId, "row"])}]}]])}),
  "https://app.example/api/zero/authorize", fetch);
  expect(response.status).toBe(400);
  expect(fetch).not.toHaveBeenCalled();
});

it("passes a source's run group list through the bridge, answered by the list grant", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const datasetId = resources[0].id;
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", pages: [], allowed: [{ kind: "run_group_list", id: datasetId }] }));
  vi.stubGlobal("fetch", fetch);
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST",
    headers: { Authorization: token }, body: JSON.stringify(["transform", [{ id: "q1", name: "runGroups.forSource", args: [{ datasetId }] }]]) }),
  "https://app.example/api/zero/authorize", async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  expect((await response.json()).queries[0].ast.table).toBe("run_group_summaries");
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
    body: JSON.stringify({ resources: [], group_lists: [{ datasetId }] }),
  }));
});

it("passes a viewer's own run group list through the bridge with own set, answered by the own-list grant", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const customBenchmarkId = resources[0].id;
  const groupId = "00000000-0000-4000-8000-000000000002";
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", pages: [], allowed: [{ kind: "own_run_group_list", id: groupId }] }));
  vi.stubGlobal("fetch", fetch);
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST",
    headers: { Authorization: token }, body: JSON.stringify(["transform", [{ id: "q1", name: "runGroups.ownForSource", args: [{ customBenchmarkId }] }]]) }),
  "https://app.example/api/zero/authorize", async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  expect((await response.json()).queries[0].ast.table).toBe("run_group_summaries");
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
    body: JSON.stringify({ resources: [], group_lists: [{ customBenchmarkId, own: true }] }),
  }));
});

/** The bridge keeps the handler's one-call batch, so a page's runs queries cost one Python authorization. */
it("passes a batch of runs queries through the bridge as one call with each benchmark scope once", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const customBenchmarkId = resources[0].id;
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", pages: [], allowed: [], run_keys: ["audience:public"] }));
  vi.stubGlobal("fetch", fetch);
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify(["transform", [{ id: "q1", name: "runs.list", args: [{ scope: { customBenchmarkId } }] },
      { id: "q2", name: "runs.active", args: [{ scope: { customBenchmarkId } }] }, { id: "q3", name: "runs.byIds", args: [{ jobIds: [customBenchmarkId] }] }]]) }),
  "https://app.example/api/zero/authorize", async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  expect((await response.json()).queries[0].ast.table).toBe("run_list_rows");
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
    body: JSON.stringify({ resources: [], run_lists: [{ customBenchmarkId }, {}] }),
  }));
});

/** Code rule 12: the bridge adds no cap, so every runs selection reaches Python to be judged. */
it("forwards every runs selection a request names: the bridge sets no count of its own", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: [], pages: [], run_keys: [] }));
  vi.stubGlobal("fetch", fetch);
  const body = JSON.stringify({ resources: [], run_lists: Array(101).fill({}) });
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body }));
  expect(response.status).toBe(200);
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({ body }));
});

it("forwards every source list a Zero request names: the bridge sets no count of its own", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const sources = Array.from({ length: 9 }, (_, i) => ({ datasetId: `00000000-0000-4000-8000-${String(i).padStart(12, "0")}` }));
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", pages: [], allowed: [] }));
  vi.stubGlobal("fetch", fetch);
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify(["transform", sources.map((args, i) => ({ id: `q${i}`, name: "runGroups.forSource", args: [args] }))]) }),
  "https://app.example/api/zero/authorize", async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
    body: JSON.stringify({ resources: [], group_lists: sources }),
  }));
});

it("forwards every resource kind a Zero query names, analyses included", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: [], pages: [] }));
  vi.stubGlobal("fetch", fetch);
  const kinds = ["task", "trial", "job", "run_group", "analysis"];
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify({ resources: kinds.map((kind) => ({ kind, id: resources[0].id })) }) }));
  expect(response.status).toBe(200);
});

it("rejects every malformed stored-page request without forwarding a partial authorization", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const selection = { benchmarkId: resources[0].id };
  for (const body of [
    { resources, pages: Array(9).fill(selection) },
    { resources, pages: [selection, { benchmarkId: "invalid" }] },
    { resources, pages: [{ ...selection, partitionId: "x".repeat(257) }] },
    { resources, pages: [{ ...selection, includeBoard: "true" }] },
    { resources, pages: [{ ...selection, role: "admin" }] },
    { resources, pages: [selection], user_id: "admin" },
    { resources, comparisons: [selection] },
    { resources, group_lists: [{ datasetId: resources[0].id, customBenchmarkId: resources[0].id }] },
    { resources, group_lists: Array(101).fill({ datasetId: resources[0].id }) },
    { resources, run_lists: [{ customBenchmarkId: "invalid" }] },
    { resources, run_lists: [{ datasetId: resources[0].id }] },
  ]) {
    expect((await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body: JSON.stringify(body) }))).status).toBe(400);
  }
  expect(fetch).not.toHaveBeenCalled();
});
