// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { spawnSync } from "node:child_process";
import { createSign, generateKeyPairSync } from "node:crypto";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { createRequire } from "node:module";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const cookieJar = vi.hoisted(() => new Map<string, string>());
const requestHeaders = vi.hoisted(/** Hold the proxy's forwarded request headers. */ () => ({ current: new Headers() }));
vi.mock("server-only", () => ({}));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn(), revalidateTag: vi.fn() }));
vi.mock("next/navigation", () => ({ redirect: vi.fn() }));
vi.mock("next/headers", () => ({
  cookies: async () => ({
    set: (name: string, value: string) => cookieJar.set(name, value),
    get: (name: string) => cookieJar.has(name) ? { name, value: cookieJar.get(name) } : undefined,
    getAll: () => Array.from(cookieJar, ([name, value]) => ({ name, value })),
    delete: (name: string | { name: string }) => cookieJar.delete(typeof name === "string" ? name : name.name),
  }),
  headers: /** Return the current proxy headers. */ async () => requestHeaders.current,
}));

afterEach(/** Clear shared mocks and stubs after each test. */ () => {
  cookieJar.clear();
  requestHeaders.current = new Headers();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.resetModules();
});

it("refreshes an expiring live request through the pinned AuthKit proxy and route", /** Check the live bridge receives the refreshed token. */ async () => {
  const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const jwks = { keys: [{ ...publicKey.export({ format: "jwk" }), kid: "synthetic-key", alg: "RS256", use: "sig" }] };
  const server = createServer(/** Serve the synthetic signing key. */ (_request, response) => {
    response.setHeader("content-type", "application/json");
    response.end(JSON.stringify(jwks));
  });
  await new Promise<void>(/** Listen only on a free loopback port. */ (resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
    vi.stubEnv("WORKOS_API_HOSTNAME", "127.0.0.1");
    vi.stubEnv("WORKOS_API_HTTPS", "false");
    vi.stubEnv("WORKOS_API_PORT", String((server.address() as AddressInfo).port));
    vi.stubEnv("WORKOS_API_KEY", "");
    vi.stubEnv("WORKOS_CLIENT_ID", "client_synthetic123");
    vi.stubEnv("WORKOS_COOKIE_PASSWORD", "synthetic-cookie-secret-with-at-least-32-characters");
    vi.stubEnv("NEXT_PUBLIC_WORKOS_REDIRECT_URI", "http://localhost:3000/auth/callback");
    const now = Math.floor(Date.now() / 1000);
    /** Sign a synthetic access token with the loopback JWKS. */
    const token = (expires: number) => {
      const unsigned = [
        Buffer.from(JSON.stringify({ alg: "RS256", kid: "synthetic-key" })).toString("base64url"),
        Buffer.from(JSON.stringify({ sub: "user_synthetic", sid: "session_synthetic", iat: now - 280, auth_time: now - 280, exp: expires })).toString("base64url"),
      ].join(".");
      return `${unsigned}.${createSign("RSA-SHA256").update(unsigned).sign(privateKey).toString("base64url")}`;
    };
    const oldToken = token(now + 20);
    const newToken = token(now + 600);
    const user = { object: "user", id: "user_synthetic", email: "developer@example.test", email_verified: true,
      first_name: null, last_name: null, profile_picture_url: null, created_at: "2026-10-01T00:00:00Z", updated_at: "2026-10-01T00:00:00Z" };
    const fetchMock = vi.fn<typeof fetch>(/** Return the synthetic token or stream. */ async (input) => String(input).includes("/live/stream")
      ? new Response("event: ready\ndata: []\n\n", { headers: { "content-type": "text/event-stream" } })
      : Response.json({ access_token: newToken, refresh_token: "synthetic-next-refresh", authentication_method: "OAuth", user }));
    vi.stubGlobal("fetch", fetchMock);
    const authkit = await import("@workos-inc/authkit-nextjs");
    await authkit.saveSession({ accessToken: oldToken, refreshToken: "synthetic-refresh", user } as never, "http://localhost:3000");
    const request = new NextRequest("http://localhost:3000/api/ge/live/stream", { headers: { Cookie: `wos-session=${cookieJar.get("wos-session")}` } });
    const { proxy } = await import("@/proxy");
    const proxied = await proxy(request, {} as never);
    if (!proxied) throw new Error("AuthKit proxy returned no response");
    const session = proxied.headers.get("x-middleware-request-x-workos-session");
    expect(session).toBeTruthy();
    expect(proxied.headers.getSetCookie().some(/** Find the refreshed session cookie. */ (cookie) => cookie.startsWith("wos-session="))).toBe(true);
    requestHeaders.current = new Headers({ "x-workos-middleware": "true", "x-workos-session": session! });
    const { GET } = await import("@/app/api/ge/[...path]/route");
    const response = await GET(request, { params: Promise.resolve({ path: ["live", "stream"] }) });
    expect(response.status).toBe(200);
    const upstream = fetchMock.mock.calls.find(/** Find the forwarded live request. */ ([input]) => String(input).includes("/live/stream"));
    expect(new Headers(upstream?.[1]?.headers).get("authorization")).toBe(`Bearer ${newToken}`);
    await response.body?.cancel();
  } finally {
    await new Promise(/** Wait for the loopback server to close. */ (resolve) => server.close(resolve));
  }
});

it.each([
  ["${AN_UNSET_VARIABLE_WITH_A_LONG_NAME}", ""],
  ["synthetic_URL-safe-cookie-secret-with-32-characters", "synthetic_URL-safe-cookie-secret-with-32-characters"],
  ["synthetic/base64+cookie/password/with+32+characters=", "synthetic/base64+cookie/password/with+32+characters="],
])("loads quoted cookie bytes through Next's actual dotenv parser: %s", (raw, expected) => {
  const nextEnv = createRequire(import.meta.resolve("next")).resolve("@next/env");
  const contents = `WORKOS_COOKIE_PASSWORD='${raw}'\n`;
  const script = `const {processEnv} = require(${JSON.stringify(nextEnv)});
const [, parsed] = processEnv([{path: '.env.local', contents: ${JSON.stringify(contents)}, env: {}}], process.cwd(), console, true);
process.stdout.write(JSON.stringify(parsed.WORKOS_COOKIE_PASSWORD));`;
  const result = spawnSync(process.execPath, ["-e", script], {
    encoding: "utf8",
    env: {
      ...process.env,
      WORKOS_COOKIE_PASSWORD: undefined,
      AN_UNSET_VARIABLE_WITH_A_LONG_NAME: undefined,
      __NEXT_PROCESSED_ENV: undefined,
    },
  });
  expect(result.status).toBe(0);
  expect(result.stderr).toBe("");
  expect(JSON.parse(result.stdout)).toBe(expected);
});

it("loads every documented Next dev env source in its actual precedence order", () => {
  const tempRoot = process.env.TMPDIR ?? join(homedir(), ".cache", "ge-next-env-tests");
  mkdirSync(tempRoot, { recursive: true, mode: 0o700 });
  const directory = mkdtempSync(join(tempRoot, "next-env-"));
  try {
    writeFileSync(join(directory, ".env.local"), "WORKOS_CLIENT_ID=client_intended\nWORKOS_API_KEY=''\nGE_IDENTITY__BACKEND=oidc\n");
    writeFileSync(join(directory, ".env.development.local"), "WORKOS_CLIENT_ID=client_stale\nWORKOS_API_KEY=sk_test_synthetic\nGE_IDENTITY__BACKEND=dev_header\n");
    writeFileSync(join(directory, ".env.development"), "WORKOS_CLAIM_TOKEN=synthetic_dev_claim\n");
    writeFileSync(join(directory, ".env"), "WORKOS_CLAIM_TOKEN=synthetic_lower_claim\n");
    const nextEnv = createRequire(import.meta.resolve("next")).resolve("@next/env");
    const script = `const {loadEnvConfig} = require(${JSON.stringify(nextEnv)});
const {combinedEnv, loadedEnvFiles} = loadEnvConfig(${JSON.stringify(directory)}, true, console, true);
process.stdout.write(JSON.stringify({client: combinedEnv.WORKOS_CLIENT_ID, key: combinedEnv.WORKOS_API_KEY, backend: combinedEnv.GE_IDENTITY__BACKEND, claim: combinedEnv.WORKOS_CLAIM_TOKEN, files: loadedEnvFiles.map(file => file.path)}));`;
    const result = spawnSync(process.execPath, ["-e", script], {
      encoding: "utf8",
      env: {
        ...process.env,
        NODE_ENV: "development",
        WORKOS_CLIENT_ID: undefined,
        WORKOS_API_KEY: undefined,
        GE_IDENTITY__BACKEND: undefined,
        WORKOS_CLAIM_TOKEN: undefined,
        __NEXT_PROCESSED_ENV: undefined,
      },
    });
    expect(result.status).toBe(0);
    expect(result.stderr).toBe("");
    expect(JSON.parse(result.stdout)).toEqual({
      client: "client_stale", key: "sk_test_synthetic", backend: "dev_header", claim: "synthetic_dev_claim",
      files: [".env.development.local", ".env.local", ".env.development", ".env"],
    });
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

it("uses real AuthKit PKCE callback and refresh without an administrative key", async () => {
  // AuthKit 4.5 checks each access token against the client's JWKS, served here on loopback.
  const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const jwks = { keys: [{ ...publicKey.export({ format: "jwk" }), kid: "synthetic-key", alg: "RS256", use: "sig" }] };
  const jwksRequests: string[] = [];
  // Serves the synthetic JWKS that AuthKit fetches for the client, recording each request path.
  const server = createServer((request, response) => {
    jwksRequests.push(request.url ?? "");
    response.setHeader("content-type", "application/json");
    response.end(JSON.stringify(jwks));
  });
  // Waits until the loopback JWKS server listens on a free port.
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    vi.stubEnv("WORKOS_API_HOSTNAME", "127.0.0.1");
    vi.stubEnv("WORKOS_API_HTTPS", "false");
    vi.stubEnv("WORKOS_API_PORT", String((server.address() as AddressInfo).port));
    vi.stubEnv("WORKOS_API_KEY", "");
    vi.stubEnv("WORKOS_CLIENT_ID", "client_synthetic123");
    vi.stubEnv("WORKOS_COOKIE_PASSWORD", "synthetic-cookie-secret-with-at-least-32-characters");
    vi.stubEnv("WORKOS_COOKIE_MAX_AGE", "28800");
    vi.stubEnv("NEXT_PUBLIC_WORKOS_REDIRECT_URI", "http://localhost:3028/auth/callback");
    vi.stubEnv("WORKOS_CLAIM_TOKEN", "");
    const unsigned = [
      Buffer.from(JSON.stringify({ alg: "RS256", kid: "synthetic-key" })).toString("base64url"),
      Buffer.from(JSON.stringify({ sub: "user_synthetic", sid: "session_synthetic", auth_time: 1790812800, exp: 2000000000 })).toString("base64url"),
    ].join(".");
    const token = `${unsigned}.${createSign("RSA-SHA256").update(unsigned).sign(privateKey).toString("base64url")}`;
    const fetchMock = vi.fn<typeof fetch>(async () => Response.json({
      access_token: token,
      refresh_token: "synthetic-refresh-token",
      authentication_method: "OAuth",
      user: {
        object: "user", id: "user_synthetic", email: "developer@example.test",
        email_verified: true, first_name: null, last_name: null,
        profile_picture_url: null, created_at: "2026-10-01T00:00:00Z", updated_at: "2026-10-01T00:00:00Z",
      },
    }));
    vi.stubGlobal("fetch", fetchMock);
    const authkit = await import("@workos-inc/authkit-nextjs");
    const url = new URL(await authkit.getSignInUrl({ redirectUri: "http://localhost:3028/auth/callback", returnTo: "/benchmarks" }));
    expect(url.searchParams.get("code_challenge_method")).toBe("S256");
    expect(url.searchParams.get("code_challenge")).toMatch(/^[A-Za-z0-9_-]{43}$/);
    const callback = new URL("http://localhost:3028/auth/callback");
    callback.searchParams.set("code", "synthetic-code");
    callback.searchParams.set("state", url.searchParams.get("state")!);
    const request = new NextRequest(callback, {
      headers: { Cookie: Array.from(cookieJar, ([name, value]) => `${name}=${value}`).join("; ") },
    });
    const response = await authkit.handleAuth({ baseURL: "http://localhost:3028" })(request);
    expect(response.status).toBe(307);
    expect(response.headers.get("location")).toBe("http://localhost:3028/benchmarks");
    expect((await authkit.refreshSession()).user?.id).toBe("user_synthetic");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const payloads = fetchMock.mock.calls.map(([, init]) => {
      expect(new Headers(init?.headers).has("Authorization")).toBe(false);
      const body = JSON.parse(String(init?.body));
      expect(body.client_id).toBe("client_synthetic123");
      expect(body).not.toHaveProperty("client_secret");
      return body;
    });
    expect(payloads[0]).toMatchObject({ grant_type: "authorization_code", code: "synthetic-code" });
    expect(payloads[0].code_verifier).toMatch(/^[A-Za-z0-9_-]{43,128}$/);
    expect(payloads[1]).toMatchObject({ grant_type: "refresh_token", refresh_token: "synthetic-refresh-token" });
    await expect(authkit.getWorkOS().userManagement.sendInvitation({ email: "invite@example.test" })).rejects.toThrow("API key required");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(jwksRequests).toEqual(["/sso/jwks/client_synthetic123"]);
  } finally {
    // Waits until the loopback JWKS server has closed.
    await new Promise((resolve) => server.close(resolve));
  }
});
