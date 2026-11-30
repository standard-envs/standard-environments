// @vitest-environment node
import { createHmac } from "node:crypto";
import { afterEach, expect, it, vi } from "vitest";
import { TOKEN_AUDIENCE, TOKEN_ISSUER } from "../../../../../../services/zero/src/token";
import { POST } from "./route";

const SECRET = "bridge-test-signing-secret-32-bytes!";
/** A sync token as the API mints one, which the Zero handler verifies under SECRET. */
function syncToken(): string {
  const now = Math.floor(Date.now() / 1000);
  const encode = /** One base64url JSON segment. */ (value: object) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const signing = `${encode({ alg: "HS256", typ: "JWT" })}.${encode({ sub: "alice", aud: TOKEN_AUDIENCE, iss: TOKEN_ISSUER, iat: now, exp: now + 300, jti: "test" })}`;
  return `${signing}.${createHmac("sha256", SECRET).update(signing).digest("base64url")}`;
}
const token = `Bearer ${syncToken()}`;
/** The viewer the handler is given: the secret its token verifies under and its stored list. */
const viewer = { secret: SECRET, held: async () => ["audience:public"] };
const resources = [{ kind: "improvement_issue", id: "00000000-0000-4000-8000-000000000001" }];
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

/** The bridge passes on each kind a Zero query still asks the endpoint about, whatever its table. */
it("forwards every resource kind the Zero handler asks Python about: analyses and campaigns too", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const asked = [{ kind: "analysis", id: resources[0].id }, { kind: "campaign", id: resources[0].id }];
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
  "https://app.example/api/zero/authorize", viewer, async (url, init) => POST(new Request(url, init)));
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
  "https://app.example/api/zero/authorize", viewer, async (url, init) => POST(new Request(url, init)));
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
  "https://app.example/api/zero/authorize", viewer, fetch);
  expect(response.status).toBe(400);
  expect(fetch).not.toHaveBeenCalled();
});

/** The real Zero handler is run on each run group, task, trial and board query with a fetch that must stay unused. */
it("answers every run group, task, trial and board query from the viewer's stored keys, so the bridge is never called for one", async () => {
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const id = resources[0].id;
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const asked = [["runGroups.forSource", { datasetId: id }, "run_group_summaries"], ["runGroups.ownForSource", { customBenchmarkId: id }, "run_group_summaries"],
    ["runGroups.idsForSource", { datasetId: id }, "run_groups"], ["runGroups.reviewEvents", { groupId: id }, "run_group_review_events"],
    ["tasks.display", { taskId: id }, "task_display_projections"], ["trials.display", { trialId: id }, "trial_display_projections"],
    ["analyzeBoards.parts", { boardId: id }, "analyze_board_parts"]] as const;
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify(["transform", asked.map(([name, args], i) => ({ id: `q${i}`, name, args: [args] }))]) }),
  "https://app.example/api/zero/authorize", viewer, async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  const asts = (await response.json()).queries.map((query: { ast: { table: string } }) => query.ast);
  expect(asts.map((ast: { table: string }) => ast.table)).toEqual(asked.map(([, , table]) => table));
  for (const ast of asts) expect(JSON.stringify(ast)).toContain(`"table":"${ast.table.replace(/^(task|trial)_.*/, "$1_keys").replace(/^run_group.*/, "run_group_keys").replace(/^analyze_board.*/, "analyze_board_keys")}"`);
  expect(fetch).not.toHaveBeenCalled();
});

/** The kinds the bridge admits come from Zero's registry, so each one a query names is forwarded. */
it("forwards every resource kind a Zero query names, analyses included", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: [], pages: [] }));
  vi.stubGlobal("fetch", fetch);
  const kinds = ["campaign", "analysis"];
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify({ resources: kinds.map((kind) => ({ kind, id: resources[0].id })) }) }));
  expect(response.status).toBe(200);
});

/** The bridge admits only the kinds a Zero query still names, so a moved kind is no longer forwarded. */
it.each(["task", "trial", "analyze_board"])("refuses the %s kind, which Zero reads from stored keys", async (kind) => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify({ resources: [{ kind, id: resources[0].id }] }) }));
  expect(response.status).toBe(400);
  expect(fetch).not.toHaveBeenCalled();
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
    // Run group queries are answered from the stored keys too, so a group list or a group id is no longer a selection.
    { resources, group_lists: [{ datasetId: resources[0].id }] },
    { resources: [{ kind: "run_group", id: resources[0].id }] },
    // A runs query is answered from the viewer's stored list, so the bridge forwards no runs selection.
    { resources, run_lists: [{}] },
    { resources: [{ kind: "job", id: resources[0].id }] },
  ]) {
    expect((await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body: JSON.stringify(body) }))).status).toBe(400);
  }
  expect(fetch).not.toHaveBeenCalled();
});
