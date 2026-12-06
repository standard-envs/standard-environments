// @vitest-environment node
import { describe, expect, it, vi } from "vitest";
import { forwardApiKeyRequest, forwardAuthenticatedRequest, forwardDevHeaderRequest } from "./api-transport";

const configuration = { origin: "https://ge.test", upstream: "https://api.internal.test" };
const path = ["harnesses", "versions"];

describe("harness source upload", /** Cover source uploads through each identity bridge. */ () => {
  it.each(["key", "session", "dev"] as const)("streams beyond 32 MiB for %s callers", /** Exercise one identity bridge. */ async (lane) => {
    const chunk = new Uint8Array(1024 * 1024);
    const body = new ReadableStream<Uint8Array>({
      /** Supply the same immutable chunk until 33 MiB has been sent. */
      start(controller) {
        for (let i = 0; i < 33; i += 1) controller.enqueue(chunk);
        controller.close();
      },
    });
    const request = new Request("https://ge.test/api/ge/harnesses/versions", {
      method: "POST", headers: { origin: configuration.origin }, body, duplex: "half",
    } as RequestInit & { duplex: "half" });
    let received = 0;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Read the real forwarded body without network I/O. */ async (_url, init) => {
      const reader = (init!.body as ReadableStream<Uint8Array>).getReader();
      for (;;) {
        const part = await reader.read();
        if (part.done) break;
        received += part.value.byteLength;
      }
      return new Response(null, { status: 201 });
    });
    const response = lane === "key"
      ? await forwardApiKeyRequest(request, path, configuration, "key", fetcher)
      : lane === "session"
        ? await forwardAuthenticatedRequest(request, path, configuration, "token", fetcher)
        : await forwardDevHeaderRequest(request, path, configuration, "user", fetcher);
    expect(response.status).toBe(201);
    expect(received).toBe(33 * 1024 * 1024);
  });
});
