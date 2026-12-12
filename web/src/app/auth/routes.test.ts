// @vitest-environment node
import { NextRequest } from "next/server";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("@workos-inc/authkit-nextjs", () => ({
  getSignInUrl: vi.fn(),
  getSignUpUrl: vi.fn(),
  handleAuth: vi.fn(),
}));

import { getSignInUrl, getSignUpUrl, handleAuth } from "@workos-inc/authkit-nextjs";
import { GET as signIn } from "./start/route";
import { GET as callback } from "./callback/route";

beforeEach(() => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  vi.stubEnv("GE_WEB_ORIGIN", "https://ge.test");
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", undefined);
});
afterEach(() => { vi.unstubAllEnvs(); vi.clearAllMocks(); });

it("starts sign-up when GE_WEB_OPEN_SIGN_UP is true with the configured callback and local return path", async () => {
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", "true");
  vi.mocked(getSignUpUrl).mockResolvedValue("https://api.workos.com/user_management/authorize?screen_hint=sign-up");
  const response = await signIn(new NextRequest("https://ge.test/auth/start?screen=sign-up&returnTo=%2Ftasks%2F123"));

  expect(getSignUpUrl).toHaveBeenCalledWith({ redirectUri: "https://ge.test/auth/callback", returnTo: "/tasks/123" });
  expect(getSignInUrl).not.toHaveBeenCalled();
  expect(response.headers.get("location")).toBe("https://api.workos.com/user_management/authorize?screen_hint=sign-up");
  expect(response.headers.get("cache-control")).toBe("no-store");
});

it("falls back to sign-in for screen=sign-up when GE_WEB_OPEN_SIGN_UP is not enabled", async () => {
  vi.mocked(getSignInUrl).mockResolvedValue("https://api.workos.com/user_management/authorize?state=sign-in");
  const response = await signIn(new NextRequest("https://ge.test/auth/start?screen=sign-up&returnTo=%2Ftasks%2F123"));

  expect(getSignInUrl).toHaveBeenCalledWith({ redirectUri: "https://ge.test/auth/callback", returnTo: "/tasks/123" });
  expect(getSignUpUrl).not.toHaveBeenCalled();
  expect(response.headers.get("location")).toBe("https://api.workos.com/user_management/authorize?state=sign-in");
  expect(response.headers.get("cache-control")).toBe("no-store");
});

it("drops an external return path when starting sign-up", async () => {
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", "true");
  vi.mocked(getSignUpUrl).mockResolvedValue("https://api.workos.com/user_management/authorize");
  await signIn(new NextRequest("https://ge.test/auth/start?screen=sign-up&returnTo=https%3A%2F%2Fattacker.invalid"));
  expect(getSignUpUrl).toHaveBeenCalledWith({ redirectUri: "https://ge.test/auth/callback", returnTo: "/benchmarks" });
});

it("forces fresh sign-in when reauthentication and sign-up are both requested", async () => {
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", "true");
  vi.mocked(getSignInUrl).mockResolvedValue("https://api.workos.com/user_management/authorize?max_age=0");
  await signIn(new NextRequest("https://ge.test/auth/start?screen=sign-up&reauth=1&returnTo=%2Fsettings"));
  expect(getSignInUrl).toHaveBeenCalledWith({ redirectUri: "https://ge.test/auth/callback", returnTo: "/settings", maxAge: 0 });
  expect(getSignUpUrl).not.toHaveBeenCalled();
});

it("starts sign-in through the configured callback and preserves a local return path", async () => {
  vi.mocked(getSignInUrl).mockResolvedValue("https://api.workos.com/user_management/authorize?state=state");
  const response = await signIn(new NextRequest("https://ge.test/auth/start?returnTo=%2Ftasks%2F123%3Ftab%3Dhistory"));

  expect(getSignInUrl).toHaveBeenCalledWith({ redirectUri: "https://ge.test/auth/callback", returnTo: "/tasks/123?tab=history" });
  expect(response.status).toBe(307);
  expect(response.headers.get("location")).toBe("https://api.workos.com/user_management/authorize?state=state");
  expect(response.headers.get("cache-control")).toBe("no-store");
});

it("forwards maxAge 0 when reauth=1 so WorkOS forces a fresh sign-in", async () => {
  vi.mocked(getSignInUrl).mockResolvedValue("https://api.workos.com/user_management/authorize?max_age=0");
  const response = await signIn(
    new NextRequest("https://ge.test/auth/start?returnTo=%2Fsettings%3Fsection%3Dfailed-runs&reauth=1"),
  );

  expect(getSignInUrl).toHaveBeenCalledWith({
    redirectUri: "https://ge.test/auth/callback",
    returnTo: "/settings?section=failed-runs",
    maxAge: 0,
  });
  expect(response.status).toBe(307);
  expect(response.headers.get("cache-control")).toBe("no-store");
});

it("starts sign-in without a return path at benchmarks", async () => {
  vi.mocked(getSignInUrl).mockResolvedValue("https://api.workos.com/user_management/authorize");
  await signIn(new NextRequest("https://ge.test/auth/start"));
  expect(getSignInUrl).toHaveBeenCalledWith({ redirectUri: "https://ge.test/auth/callback", returnTo: "/benchmarks" });
});

it("sanitizes an external return path at the sign-in route boundary", async () => {
  vi.mocked(getSignInUrl).mockResolvedValue("https://api.workos.com/user_management/authorize");
  await signIn(new NextRequest("https://ge.test/auth/start?returnTo=https%3A%2F%2Fattacker.invalid%2Fstolen"));
  expect(getSignInUrl).toHaveBeenCalledWith({ redirectUri: "https://ge.test/auth/callback", returnTo: "/benchmarks" });
});

it.each(["//evil.invalid/x", "/auth/callback?code=forged", "/tasks%0d%0aSet-Cookie:x=1", "/tasks\nx"])("falls back to the default return path for a hostile returnTo: %s", async (hostile) => {
  vi.mocked(getSignInUrl).mockResolvedValue("https://api.workos.com/user_management/authorize");
  const url = new URL("https://ge.test/auth/start");
  url.searchParams.set("returnTo", decodeURIComponent(hostile));
  await signIn(new NextRequest(url));
  expect(getSignInUrl).toHaveBeenCalledWith({ redirectUri: "https://ge.test/auth/callback", returnTo: "/benchmarks" });
});

it("returns a non-cacheable generic error when callback verification rejects sensitive input", async () => {
  vi.mocked(handleAuth).mockImplementation((options) => async () => {
    return options!.onError!({ error: new Error("synthetic-sensitive-code") } as never);
  });
  const response = await callback(new NextRequest("https://ge.test/auth/callback?code=synthetic-sensitive-code&state=invalid"));

  expect(response.status).toBe(400);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(await response.text()).toBe("Sign-in failed. Return to /auth/sign-in to try again.");
  expect(handleAuth).toHaveBeenCalledWith(expect.objectContaining({ baseURL: "https://ge.test", returnPathname: "/benchmarks" }));
});

it("does not expose authentication routes in development identity mode", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  expect((await signIn(new NextRequest("https://ge.test/auth/start"))).status).toBe(404);
  expect((await callback(new NextRequest("https://ge.test/auth/callback"))).status).toBe(404);
  expect(getSignInUrl).not.toHaveBeenCalled();
  expect(handleAuth).not.toHaveBeenCalled();
});
