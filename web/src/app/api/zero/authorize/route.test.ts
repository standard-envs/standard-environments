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
it("forwards every resource kind the Zero handler asks Python about: analyses and improvement issues", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const asked = [{ kind: "analysis", id: resources[0].id }, { kind: "improvement_issue", id: resources[0].id }];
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

/** A Zero service of the release before stored page keys still posts its page selections, so the bridge keeps forwarding them until the endpoint goes. */
it.each([
  ["benchmark", { benchmarkId: resources[0].id, groupId: null, partitionId: null }],
  ["dataset", { datasetId: resources[0].id, groupId: resources[0].id, partitionId: null }],
  ["benchmark model", { settingsId: resources[0].id, owner: "benchmark" as const }],
  ["dataset model", { settingsId: resources[0].id, owner: "dataset" as const }],
] as const)("still forwards a bounded %s page selection, with or without its board, for an earlier Zero service", /** The selection reaches the endpoint unchanged, alone and with its board. */ async (_kind, page) => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(/** The endpoint allows nothing and names no page. */ async () => Response.json({ user_id: "alice", allowed: [], pages: [] }));
  vi.stubGlobal("fetch", fetch);
  for (const pages of [[page], [{ ...page, includeBoard: true }]]) {
    const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body: JSON.stringify({ resources: [], pages }) }));
    expect(response.status).toBe(200);
    expect(fetch).toHaveBeenLastCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({
      headers: { Authorization: token, "Content-Type": "application/json" }, body: JSON.stringify({ resources: [], pages }),
    }));
  }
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

/** The real Zero handler is run on each run group, task, trial, board, stored page and evidence query with a fetch that must stay unused. */
it("answers every run group, task, trial, board, stored page and evidence query from the viewer's stored keys, so the bridge is never called for one", async () => {
  const { handleRequest } = await import("../../../../../../services/zero/src/handler");
  const id = resources[0].id;
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const evidence = { page: { benchmarkId: id, groupId: null, partitionId: null }, pageId: id, boardId: id, part: JSON.stringify(["pageEvidence", id, "row"]) };
  // Each query with its own table and the key table its rows are matched through.
  const asked = [["runGroups.forSource", { datasetId: id }, "run_group_summaries", "run_group_keys"], ["runGroups.ownForSource", { customBenchmarkId: id }, "run_group_summaries", "run_group_keys"],
    ["runGroups.idsForSource", { datasetId: id }, "run_groups", "run_group_keys"], ["runGroups.reviewEvents", { groupId: id }, "run_group_review_events", "run_group_keys"],
    ["tasks.display", { taskId: id }, "task_display_projections", "task_keys"], ["trials.display", { trialId: id }, "trial_display_projections", "trial_keys"],
    ["analyzeBoards.parts", { boardId: id }, "analyze_board_parts", "analyze_board_keys"],
    ["leaderboards.page", { benchmarkId: id }, "analyze_group_stats", "analyze_page_keys"], ["leaderboards.datasetPage", { datasetId: id, groupId: id }, "analyze_dataset_stats", "analyze_page_keys"],
    ["leaderboards.modelPage", { settingsId: id }, "analyze_model_stats", "analyze_page_keys"], ["leaderboards.datasetModelPage", { settingsId: id }, "analyze_dataset_model_stats", "analyze_page_keys"],
    ["leaderboards.evidence", evidence, "analyze_board_parts", "analyze_page_keys"]] as const;
  const response = await handleRequest(new Request("https://zero.example/query", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify(["transform", asked.map(([name, args], i) => ({ id: `q${i}`, name, args: [args] }))]) }),
  "https://app.example/api/zero/authorize", viewer, async (url, init) => POST(new Request(url, init)));
  expect(response.status).toBe(200);
  const asts = (await response.json()).queries.map((query: { ast: { table: string } }) => query.ast);
  expect(asts.map((ast: { table: string }) => ast.table)).toEqual(asked.map(([, , table]) => table));
  for (const [i, ast] of asts.entries()) expect(JSON.stringify(ast)).toContain(`"table":"${asked[i][3]}"`);
  expect(fetch).not.toHaveBeenCalled();
});

/** The kinds the bridge admits come from Zero's registry, so each one a query names is forwarded. */
it("forwards every resource kind a Zero query names, analyses included", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: [], pages: [] }));
  vi.stubGlobal("fetch", fetch);
  const kinds = ["improvement_issue", "analysis"];
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token },
    body: JSON.stringify({ resources: kinds.map((kind) => ({ kind, id: resources[0].id })) }) }));
  expect(response.status).toBe(200);
});

/** The bridge admits only the kinds a Zero query still names, so a moved kind is no longer forwarded. */
it.each(["task", "trial", "analyze_board", "campaign"])("refuses the %s kind, which Zero reads from stored keys", async (kind) => {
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
