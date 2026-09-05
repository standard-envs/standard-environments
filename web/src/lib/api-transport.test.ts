// @vitest-environment node
import { describe, expect, it, vi } from "vitest";
import { forwardAuthenticatedRequest } from "./api-transport";

const configuration = { origin: "https://ge.test", upstream: "https://api.internal.test" };

describe("authenticated API bridge", () => {
  it("forwards only the session token and approved headers", async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response("{}", { headers: {
      "content-type": "application/json", "set-cookie": "upstream-admin=secret", "x-private": "private",
    }}));
    const request = new Request("https://ge.test/api/ge/tasks?mine=true", { headers: {
      Authorization: "Bearer attacker", "X-Dev-User": "dev-admin", Cookie: "wos-session=secret",
      "X-WorkOS-Session": "forged", "Idempotency-Key": "request-1",
    }});
    const response = await forwardAuthenticatedRequest(request, ["tasks"], configuration, "verified-token", fetcher);
    const [url, init] = fetcher.mock.calls[0];
    expect(String(url)).toBe("https://api.internal.test/tasks?mine=true");
    expect(Object.fromEntries(new Headers(init?.headers))).toEqual({ authorization: "Bearer verified-token", "idempotency-key": "request-1" });
    expect(init?.redirect).toBe("manual");
    expect(response.headers.get("set-cookie")).toBeNull();
    expect(response.headers.get("x-private")).toBeNull();
    expect(response.headers.get("cache-control")).toBe("no-store");
  });

  it.each([null, "https://attacker.test", "null"])("rejects mutation from origin %s before forwarding", async (origin) => {
    const fetcher = vi.fn<typeof fetch>();
    const request = new Request("https://ge.test/api/ge/settings/credentials", {
      method: "POST", headers: origin ? { origin } : {}, body: "secret",
    });
    expect((await forwardAuthenticatedRequest(request, ["settings", "credentials"], configuration, "token", fetcher)).status).toBe(403);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("streams uploads and responses without forwarding cookies", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
      expect(await new Response(init?.body).text()).toBe("upload");
      return new Response("event: progress\ndata: running\n\n", { headers: { "content-type": "text/event-stream" } });
    });
    const request = new Request("https://ge.test/api/ge/bundles", { method: "POST", headers: { origin: configuration.origin }, body: "upload" });
    const response = await forwardAuthenticatedRequest(request, ["bundles"], configuration, "token", fetcher);
    expect(response.headers.get("content-type")).toBe("text/event-stream");
    expect(await response.text()).toContain("data: running");
  });

  it.each([["..", "admin"], ["\\attacker"], [""]])("refuses unsafe path %s", async (...path) => {
    const fetcher = vi.fn<typeof fetch>();
    expect((await forwardAuthenticatedRequest(new Request("https://ge.test/"), path, configuration, "token", fetcher)).status).toBe(400);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("encodes a path segment rather than turning it into a new upstream origin", async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response("{}"));
    await forwardAuthenticatedRequest(new Request("https://ge.test/"), ["models", "https://attacker.test/a"], configuration, "token", fetcher);
    expect(String(fetcher.mock.calls[0][0])).toBe("https://api.internal.test/models/https%3A%2F%2Fattacker.test%2Fa");
  });

  it("does not follow redirects to another origin", async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status: 302, headers: { location: "https://attacker.test" } }));
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/"), ["tasks"], configuration, "token", fetcher);
    expect(response.status).toBe(502);
    expect(response.headers.get("location")).toBeNull();
  });

  it("returns an actionable failure without echoing secrets from upstream errors", async () => {
    const fetcher = vi.fn<typeof fetch>().mockRejectedValue(new Error("Bearer sensitive-value"));
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/"), ["tasks"], configuration, "token", fetcher);
    expect(response.status).toBe(502);
    expect(await response.text()).not.toContain("sensitive-value");
  });

  it("rejects an oversized declared upload before calling upstream", async () => {
    const fetcher = vi.fn<typeof fetch>();
    const request = new Request("https://ge.test/", { method: "POST", headers: { origin: configuration.origin, "content-length": String(129 * 1024 * 1024) } });
    expect((await forwardAuthenticatedRequest(request, ["bundles"], configuration, "token", fetcher)).status).toBe(413);
    expect(fetcher).not.toHaveBeenCalled();
  });
});
