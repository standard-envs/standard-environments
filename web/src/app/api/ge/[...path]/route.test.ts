// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";

vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn() }));

const cookieStore = new Map<string, string>();
vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => ({
    get: (name: string) => (cookieStore.has(name) ? { name, value: cookieStore.get(name)! } : undefined),
  })),
}));

vi.mock("@/lib/api-transport", () => ({
  forwardAuthenticatedRequest: vi.fn(async () => new Response("oidc-ok")),
  forwardDevHeaderRequest: vi.fn(async () => new Response("dev-ok")),
}));

import { withAuth } from "@workos-inc/authkit-nextjs";
import { forwardAuthenticatedRequest, forwardDevHeaderRequest } from "@/lib/api-transport";
import { GET } from "./route";

afterEach(() => {
  vi.unstubAllEnvs();
  cookieStore.clear();
  vi.clearAllMocks();
});

function request(path: string) {
  return { request: new Request(`https://ge.test/api/ge/${path}`), context: { params: Promise.resolve({ path: path.split("/") }) } };
}

it("forwards through the OIDC bridge with the session's bearer token", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "verified-token" } as never);
  const { request: req, context } = request("tasks");

  const response = await GET(req, context);

  expect(await response.text()).toBe("oidc-ok");
  expect(forwardAuthenticatedRequest).toHaveBeenCalledWith(req, ["tasks"], expect.anything(), "verified-token");
  expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
});

it("returns 401 without forwarding when there is no WorkOS session", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  const { request: req, context } = request("tasks");

  const response = await GET(req, context);

  expect(response.status).toBe(401);
  expect(forwardAuthenticatedRequest).not.toHaveBeenCalled();
});

it("forwards through the dev bridge with the cookie-selected fixture, not a browser header (ticket 403)", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  cookieStore.set("ge-dev-user", "dev-admin");
  const { request: req, context } = request("tasks");

  const response = await GET(req, context);

  expect(await response.text()).toBe("dev-ok");
  expect(forwardDevHeaderRequest).toHaveBeenCalledWith(req, ["tasks"], expect.anything(), "dev-admin");
  expect(forwardAuthenticatedRequest).not.toHaveBeenCalled();
  expect(withAuth).not.toHaveBeenCalled();
});

it("defaults to dev-contributor when no dev identity cookie is set", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  const { request: req, context } = request("tasks");

  await GET(req, context);

  expect(forwardDevHeaderRequest).toHaveBeenCalledWith(req, ["tasks"], expect.anything(), "dev-contributor");
});

it("fails closed rather than serving the dev bridge outside local", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
  const { request: req, context } = request("tasks");

  await expect(GET(req, context)).rejects.toThrow("local-only");
  expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
});
