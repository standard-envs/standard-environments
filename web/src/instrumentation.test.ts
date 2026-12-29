// @vitest-environment node
import { once } from "node:events";
import { createServer } from "node:http";
import { expect, it, vi } from "vitest";

import { register } from "./instrumentation";

it("tags private HTTP responses and preserves public guides and assets", { timeout: 3000 }, /** Exercise the Node hook on the wire. */ async () => {
  vi.stubEnv("NEXT_RUNTIME", "nodejs");
  const server = createServer(/** Serve a redirect or a streamed body with two cookies. */ (request, response) => {
    if (request.url === "/docs/settings-admin") {
      response.statusCode = 307;
      response.setHeader("Location", "/benchmarks?docs=settings-admin");
    }
    response.setHeader("Cache-Control", "no-store");
    response.setHeader("Set-Cookie", ["a=1; Path=/", "b=2; Path=/"]);
    response.write("first");
    response.end("second");
  });
  try {
    await Promise.all([register(), register()]);
    const signal = AbortSignal.timeout(2000);
    server.listen(0, "127.0.0.1");
    await once(server, "listening", { signal });
    const address = server.address();
    if (!address || typeof address === "string") throw new Error("Expected a TCP listener");
    const origin = `http://127.0.0.1:${address.port}`;
    const publicPaths = [
      "/docs", "/docs/quickstart?docsBlock=one", "/docs/billing", "/robots.txt", "/sitemap.xml",
      "/_next/static/chunks/app.js", "/_next/image?url=test", "/icon", "/favicon.ico", "/opengraph-image",
    ];
    const privatePaths = [
      "/", "/benchmarks", "/auth/sign-in", "/auth/signed-out", "/auth/callback", "/api/ge/docs/images",
      "/api/stripe/webhook", "/health", "/blog/draft-access", "/llms.txt", "/trials/record.json",
      "/docs/settings-admin", "/docs/settings-people-usage", "/docs/no-such-guide", "/docs/Quickstart",
      "/docs/quickstart/edit", "/docs/quickstart/", "/docs//quickstart", "/_next/static-other", "/unknown",
    ];
    for (const method of ["GET", "HEAD"]) {
      for (const path of [...publicPaths, ...privatePaths]) {
        const response = await fetch(origin + path, { method, redirect: "manual", signal });
        const expected = publicPaths.includes(path) ? null : "noindex, nofollow";
        expect(response.headers.get("x-robots-tag"), `${method} ${path}`).toBe(expected);
        const redirected = path === "/docs/settings-admin";
        expect(response.status).toBe(redirected ? 307 : 200);
        expect(response.headers.get("location")).toBe(redirected ? "/benchmarks?docs=settings-admin" : null);
        expect(response.headers.getSetCookie()).toEqual(["a=1; Path=/", "b=2; Path=/"]);
        expect(response.headers.get("cache-control")).toBe("no-store");
        expect(await response.text()).toBe(method === "HEAD" ? "" : "firstsecond");
      }
    }
  } finally {
    vi.unstubAllEnvs();
    server.closeAllConnections();
    await server[Symbol.asyncDispose]();
  }
});
