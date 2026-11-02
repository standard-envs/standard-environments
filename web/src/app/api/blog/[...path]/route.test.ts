// @vitest-environment node
// Test callbacks take no docstring: the test title says what each does.
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DELETE, GET, POST } from "./route";

// A review-link token as ge_api.services.blog_reviews.link_token mints it (HS256 JWT).
const TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJyIiwiYXVkIjoiZ2UtYmxvZy1yZXZpZXcifQ.c2ln";
/** The route params Next passes for `path`. */
const context = (...path: string[]) => ({ params: Promise.resolve({ path }) });
/** The API stub: records each forwarded call and answers ok. */
const upstream = vi.fn(async () => Response.json({ ok: true }));

beforeEach(() => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", upstream);
  upstream.mockClear();
});
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards the Worker's bearer unchanged to the API's blog route, with no session or cookie", async () => {
  const request = new Request("https://dev.example/api/blog/review/session", {
    headers: { Authorization: `Bearer ${TOKEN}`, Cookie: "wos-session=secret", "X-Dev-User": "dev-admin" },
  });
  const response = await GET(request, context("review", "session"));
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("no-store");
  const [url, init] = upstream.mock.calls[0] as unknown as [URL, RequestInit];
  expect(String(url)).toBe("http://127.0.0.1:8001/blog/review/session");
  const sent = init.headers as Headers;
  expect(sent.get("authorization")).toBe(`Bearer ${TOKEN}`);
  expect(sent.get("cookie")).toBeNull();
  expect(sent.get("x-dev-user")).toBeNull();
});

it("forwards a public comment post with no credential at all", async () => {
  const request = new Request("https://dev.example/api/blog/comments", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ post: "/blog/x/", body: "Hi" }),
  });
  expect((await POST(request, context("comments"))).status).toBe(200);
  const [url, init] = upstream.mock.calls[0] as unknown as [URL, RequestInit];
  expect(String(url)).toBe("http://127.0.0.1:8001/blog/comments");
  expect((init.headers as Headers).get("authorization")).toBeNull();
});

it("forwards the landing's counts read with no credential", async () => {
  const response = await GET(new Request("https://dev.example/api/blog/site-counts"), context("site-counts"));
  expect(response.status).toBe(200);
  const [url, init] = upstream.mock.calls[0] as unknown as [URL, RequestInit];
  expect(String(url)).toBe("http://127.0.0.1:8001/blog/site-counts");
  expect((init.headers as Headers).get("authorization")).toBeNull();
});

it("forwards an author delete with the query string kept", async () => {
  const request = new Request("https://dev.example/api/blog/reviews/reviewers/r1?x=1", {
    method: "DELETE", headers: { Authorization: `Bearer ${TOKEN}` },
  });
  expect((await DELETE(request, context("reviews", "reviewers", "r1"))).status).toBe(200);
  expect(String((upstream.mock.calls[0] as unknown as [URL])[0])).toBe("http://127.0.0.1:8001/blog/reviews/reviewers/r1?x=1");
});

it.each([
  ["a malformed bearer", { Authorization: "Bearer not-a-jwt" }, ["review", "session"], 401],
  ["a non-bearer scheme", { Authorization: `Basic ${TOKEN}` }, ["review", "session"], 401],
  ["another API route", { Authorization: `Bearer ${TOKEN}` }, ["draft-access"], 404],
  ["the API root", {}, ["..", "tasks"], 404],
])("refuses %s without calling the API", async (_, headers, path, status) => {
  const response = await GET(new Request(`https://dev.example/api/blog/${path.join("/")}`, { headers }), context(...path));
  expect(response.status).toBe(status);
  expect(upstream).not.toHaveBeenCalled();
});

/** Confirms a 413 page cursor and Link header survive the web bridge. */
it("keeps comment pagination headers through the bridge on 413", async () => {
  upstream.mockResolvedValueOnce(Response.json({ detail: "Stored comment exceeds the display limit." }, { status: 413, headers: { "x-next-cursor": "next-page", link: '<?cursor=next-page&limit=50>; rel="next"' } }));
  const response = await GET(new Request("https://dev.example/api/blog/comments?post=%2Fblog%2Fx%2F&cursor=last-page"), context("comments"));
  expect(response.status).toBe(413);
  expect(response.headers.get("x-next-cursor")).toBe("next-page");
  expect(response.headers.get("link")).toBe('<?cursor=next-page&limit=50>; rel="next"');
  expect(String((upstream.mock.calls[0] as unknown as [URL])[0])).toContain("cursor=last-page");
});

/** Confirms oversized comment request streams are refused without a declared length. */
it("refuses an oversized comment stream without relying on Content-Length", async () => {
  const body = new ReadableStream<Uint8Array>({
    /** Provides an oversized chunk for the request-body limit check. */
    start(controller) { controller.enqueue(new Uint8Array(64 * 1024 + 1)); controller.close(); },
  });
  upstream.mockImplementationOnce(/** Reads the forwarded body before returning a successful stub response. */ async (...args: unknown[]) => {
    await new Response((args[1] as RequestInit).body).text();
    return Response.json({ ok: true });
  });
  const request = new Request("https://dev.example/api/blog/comments", { method: "POST", body, duplex: "half" } as RequestInit);
  expect((await POST(request, context("comments"))).status).toBe(413);
  expect(upstream).toHaveBeenCalledOnce();
});
