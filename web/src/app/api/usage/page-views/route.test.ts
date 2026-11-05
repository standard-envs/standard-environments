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

/** A page-view beacon as `sendPageView` posts it, to the host the browser addressed. */
function beacon(body: unknown, host = "localhost:3000") {
  return new Request(`http://${host}/api/usage/page-views`, {
    method: "POST",
    headers: { "content-type": "application/json", host },
    body: JSON.stringify(body),
  });
}

it("logs one page_view line naming the WorkOS session's user, with no API call", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "user_01ALICE" }, accessToken: "token" } as never);
  const fetchSpy = vi.spyOn(globalThis, "fetch");

  const response = await POST(beacon({ path: "/runs/0b8e" }));

  expect(response.status).toBe(204);
  expect(lines).toEqual(['page_view {"path":"/runs/0b8e","user":"user_01ALICE"}']);
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("refuses a beacon with no session and logs nothing", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);

  const response = await POST(beacon({ path: "/runs" }));

  expect(response.status).toBe(401);
  expect(lines).toEqual([]);
});

it.each([{ path: "/runs?tab=1" }, { path: "runs" }, { page: "/runs" }, "/runs"])(
  "refuses %j, which is no bare path, and logs nothing",
  async (body) => {
    vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
    vi.mocked(withAuth).mockResolvedValue({ user: { id: "user_01ALICE" } } as never);

    const response = await POST(beacon(body));

    expect(response.status).toBe(400);
    expect(lines).toEqual([]);
  },
);

it("names the role switcher's user on the local dev bridge", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  cookieStore.set(devUserCookieName("3092"), "dev-admin");

  const response = await POST(beacon({ path: "/settings" }, "localhost:3092"));

  expect(response.status).toBe(204);
  expect(lines).toEqual(['page_view {"path":"/settings","user":"dev-admin"}']);
  expect(withAuth).not.toHaveBeenCalled();
});

it("refuses the dev bridge to a caller that is not on loopback", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");

  const response = await POST(beacon({ path: "/runs" }, "ge.example.com"));

  expect(response.status).toBe(401);
  expect(lines).toEqual([]);
});
