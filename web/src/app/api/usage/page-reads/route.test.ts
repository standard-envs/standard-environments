// @vitest-environment node
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn() }));

const cookieStore = new Map<string, string>();
vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => ({
    get: (name: string) => (cookieStore.has(name) ? { name, value: cookieStore.get(name)! } : undefined),
  })),
}));

import { withAuth } from "@workos-inc/authkit-nextjs";
import { devUserCookieName } from "@/lib/identity-store";
import registry from "@/lib/page-reads.json";
import { POST } from "./route";

let lines: string[] = [];

beforeEach(() => {
  lines = [];
  vi.spyOn(console, "info").mockImplementation((line: string) => void lines.push(line));
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  cookieStore.clear();
});

/** A beacon as `page-reads.ts` posts it, to the host the browser addressed. */
function beacon(body: unknown, host = "localhost:3000") {
  return new Request(`http://${host}/api/usage/page-reads`, {
    method: "POST",
    headers: { "content-type": "application/json", host },
    body: JSON.stringify(body),
  });
}

const load = { kind: "load", path: "/benchmarks/custom/abc", view: "leaderboard", nav: "hard", contentMs: 4120, tokenMs: 180, connectedMs: 640, firstRowsMs: 1050 };
const fallback = { kind: "fallback", path: "/runs", view: null, read: "runs.list", reason: "not-answering" };

/** Sign in as the WorkOS user the beacon will name. */
function signedIn() {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "user_01ALICE" }, accessToken: "token" } as never);
}

it("logs one page_load line in the shape the usage charts parse, naming the session's user", async () => {
  signedIn();
  const fetchSpy = vi.spyOn(globalThis, "fetch");

  const response = await POST(beacon(load));

  expect(response.status).toBe(204);
  expect(lines).toEqual([`${registry.tags.load} {"path":"/benchmarks/custom/abc","view":"leaderboard","nav":"hard","content_ms":4120,"token_ms":180,"connected_ms":640,"first_rows_ms":1050,"user":"user_01ALICE"}`]);
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("logs one read_fallback line, and a page with no Zero read logs null parts", async () => {
  signedIn();

  expect((await POST(beacon(fallback))).status).toBe(204);
  expect((await POST(beacon({ ...load, view: null, tokenMs: null, connectedMs: null, firstRowsMs: null }))).status).toBe(204);

  expect(lines).toEqual([
    `${registry.tags.fallback} {"path":"/runs","view":null,"read":"runs.list","reason":"not-answering","user":"user_01ALICE"}`,
    `${registry.tags.load} {"path":"/benchmarks/custom/abc","view":null,"nav":"hard","content_ms":4120,"token_ms":null,"connected_ms":null,"first_rows_ms":null,"user":"user_01ALICE"}`,
  ]);
});

it("refuses a beacon with no session and logs nothing", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);

  expect((await POST(beacon(load))).status).toBe(401);
  expect((await POST(beacon(fallback))).status).toBe(401);
  expect(lines).toEqual([]);
});

it.each([
  ["a query string in the path", { ...load, path: "/runs?tab=1" }],
  ["a path with no leading slash", { ...fallback, path: "runs" }],
  ["a view in capitals", { ...load, view: "Leaderboard" }],
  ["an unknown reason", { ...fallback, reason: "because" }],
  ["a navigation that is neither hard nor soft", { ...load, nav: "warm" }],
  ["a negative time", { ...load, contentMs: -1 }],
  ["a time that is no number", { ...load, tokenMs: "soon" }],
  ["a field the shape does not name", { ...fallback, extra: "x" }],
  ["a kind it does not know", { ...fallback, kind: "page_view" }],
  ["a bare string", "/runs"],
])("refuses %s, and logs nothing", async (_name, body) => {
  signedIn();

  expect((await POST(beacon(body))).status).toBe(400);
  expect(lines).toEqual([]);
});

it("accepts every reason the registry names, and no other", async () => {
  signedIn();

  for (const reason of Object.keys(registry.reasons)) expect((await POST(beacon({ ...fallback, reason }))).status).toBe(204);

  expect(lines).toHaveLength(Object.keys(registry.reasons).length);
});

it("names the role switcher's user on the local dev bridge, and refuses a caller off loopback", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  cookieStore.set(devUserCookieName("3092"), "dev-admin");

  expect((await POST(beacon(fallback, "localhost:3092"))).status).toBe(204);
  expect(lines[0]).toContain('"user":"dev-admin"');
  expect((await POST(beacon(fallback, "ge.example.com"))).status).toBe(401);
  expect(lines).toHaveLength(1);
});
