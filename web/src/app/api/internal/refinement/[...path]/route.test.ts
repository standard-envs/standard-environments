// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { POST } from "./route";

const job = "0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10";
const body = JSON.stringify({ access: "write" });
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

/** Send one call for *path* to the relay, with the API answering through *fetch*. */
function call(path: string[], fetch: typeof globalThis.fetch, headers: Record<string, string> = {}, sent: BodyInit = body): Promise<Response> {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", fetch);
  const request = new Request("https://app.example/api/internal/refinement/x", { method: "POST", headers, body: sent, duplex: "half" } as RequestInit);
  return POST(request, { params: Promise.resolve({ path }) });
}

it("forwards the body, the identity and the job key, and nothing else the caller sent", async () => {
  const fetch = vi.fn(async () => Response.json({ token: "t" }));
  await call(["jobs", job, "github-token"], fetch as never, { Authorization: "Bearer a.b.c", "X-Refinement-Job-Key": "key", Cookie: "wos-session=secret", "X-Dev-User": "admin" });
  const [target, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
  expect(target).toBe(`http://127.0.0.1:8001/internal/refinement/jobs/${job}/github-token`);
  expect(init).toMatchObject({ method: "POST", redirect: "error" });
  expect(init.headers).toStrictEqual({ "Content-Type": "application/json", authorization: "Bearer a.b.c", "x-refinement-job-key": "key" });
  expect(Buffer.from(init.body as Uint8Array).toString()).toBe(body);
});

it("passes an MCP call on with its protocol headers, and its answer piece by piece", async () => {
  let api!: ReadableStreamDefaultController<Uint8Array>;
  const answer = new ReadableStream<Uint8Array>({ start(controller) { api = controller; } });
  const fetch = vi.fn(async () => new Response(answer, { headers: { "Content-Type": "text/event-stream" } }));
  const response = await call(["jobs", job, "mcp"], fetch as never, {
    Authorization: "Bearer a.b.c", "X-Refinement-Job-Key": "key", Accept: "application/json, text/event-stream",
    "Mcp-Protocol-Version": "2025-06-18", "Mcp-Method": "tools/call", Cookie: "session=1", "X-Mcp-Other": "no",
  });
  const [target, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
  expect(target).toBe(`http://127.0.0.1:8001/internal/refinement/jobs/${job}/mcp`);
  expect(init.headers).toStrictEqual({
    "Content-Type": "application/json", authorization: "Bearer a.b.c", "x-refinement-job-key": "key",
    accept: "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18", "mcp-method": "tools/call",
  });
  expect(response.headers.get("content-type")).toBe("text/event-stream");
  const reader = response.body!.getReader();
  for (const piece of ["data: 1\n\n", "data: 2\n\n"]) {
    // The API's answer is still open here, so a relay that waited for its end would never hand this piece over.
    api.enqueue(new TextEncoder().encode(piece));
    expect(new TextDecoder().decode((await reader.read()).value)).toBe(piece);
  }
  api.close();
  expect((await reader.read()).done).toBe(true);
});

it("keeps an MCP call's headers off every other route", async () => {
  const fetch = vi.fn(async () => Response.json({}));
  await call(["jobs", job, "linear"], fetch as never, { Accept: "text/event-stream", "Mcp-Method": "tools/call" });
  const [, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
  expect(init.headers).toStrictEqual({ "Content-Type": "application/json" });
});

it.each([200, 402, 409])("returns the API's own %i and body, marked never to be stored", async (status) => {
  const response = await call(["jobs"], (async () => Response.json({ detail: "why" }, { status, headers: { "Set-Cookie": "a=b" } })) as never);
  expect(response.status).toBe(status);
  expect(await response.json()).toEqual({ detail: "why" });
  expect(Object.fromEntries(response.headers)).toEqual({ "cache-control": "no-store", "content-type": "application/json" });
});

it("tells a refused caller when to ask again, as the API said", async () => {
  const response = await call(["jobs", job, "roles", "a", "sign-in"], (async () => Response.json({ detail: "busy" }, { status: 409, headers: { "Retry-After": "70" } })) as never);
  expect(response.headers.get("retry-after")).toBe("70");
});

it("passes a finish's empty answer on", async () => {
  const response = await call(["jobs", job, "finish"], (async () => new Response(null, { status: 204 })) as never);
  expect(response.status).toBe(204);
});

it.each(["jobs", "notices", `jobs/${job}/github-token`, `jobs/${job}/finish`, `jobs/${job}/notices`, `jobs/${job}/run`, `jobs/${job}/database`, `jobs/${job}/linear`, `jobs/${job}/mcp`, `jobs/${job}/eval-inputs`, `jobs/${job}/session`, `workflows/${job}/github-token`, `workflows/${job}/agent`, `jobs/${job}/roles/some-role_2/access`, `jobs/${job}/roles/some-role_2/sign-in`])("passes on %s", async (path) => {
  const fetch = vi.fn(async () => Response.json({}));
  await call(path.split("/"), fetch as never);
  expect(fetch.mock.calls).toEqual([[`http://127.0.0.1:8001/internal/refinement/${path}`, expect.anything()]]);
});

it.each([
  "../gateway/saved-keys", "gateway/saved-keys", "made-up", "jobs/", "jobs/..", `jobs/${job}`, `jobs/${job}/other`,
  `jobs/${job}/finish/more`, `jobs/${job}/finish?a=b`, "jobs/../github-token", `workflows/${job}/finish`, `x/jobs`,
  `jobs/${job}/roles/a`, `jobs/${job}/roles/a/other`, `jobs/${job}/roles/a/b/access`, `jobs/${job}/roles/../access`, `jobs/${job}/roles//access`,
  "notices/", `notices/${job}`, "jobs/notices", `jobs/${job}/notices/more`, `workflows/${job}/notices`,
  "run", "jobs/run", `jobs/${job}/run/more`, `workflows/${job}/run`,
  "database", `jobs/${job}/database/more`, `workflows/${job}/database`,
  "linear", `jobs/${job}/linear/more`, `workflows/${job}/linear`,
  "mcp", `jobs/${job}/mcp/more`, `workflows/${job}/mcp`,
  "eval-inputs", `jobs/${job}/eval-inputs/more`, `workflows/${job}/eval-inputs`,
])("never calls the API for %s, which it does not list", async (path) => {
  const fetch = vi.fn();
  const response = await call(path.split("/"), fetch);
  expect(response.status).toBe(404);
  expect(fetch).not.toHaveBeenCalled();
});

it("hands a session's batch on unread, so the API refuses a stranger before anyone holds it", async () => {
  const pull = vi.fn((controller: ReadableStreamDefaultController) => { controller.enqueue(new Uint8Array(1)); controller.close(); });
  const batch = new ReadableStream({ pull }, { highWaterMark: 0 });
  const response = await call(["jobs", job, "session"], (async () => new Response(null, { status: 401 })) as never, {}, batch);
  expect(response.status).toBe(401);
  expect(pull).not.toHaveBeenCalled();
});

it("refuses any other call past the shared cap", async () => {
  const fetch = vi.fn();
  expect((await call(["jobs", job, "notices"], fetch, {}, new Uint8Array(4 * 1024 * 1024))).status).toBe(413);
  expect(fetch).not.toHaveBeenCalled();
});

it("answers a POST only", async () => {
  expect(Object.keys(await import("./route")).filter((name) => name === name.toUpperCase())).toEqual(["POST"]);
});

it("answers 503 when the API cannot be reached, so the service tries again", async () => {
  const response = await call(["jobs"], (async () => { throw new Error("connection refused"); }) as never);
  expect(response.status).toBe(503);
});
