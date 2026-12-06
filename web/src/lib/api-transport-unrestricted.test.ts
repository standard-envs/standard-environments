// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest";
import { forwardApiKeyRequest, forwardAuthenticatedRequest, forwardBearerRequest, forwardDevHeaderRequest } from "./api-transport";

const configuration = { origin: "https://ge.test", upstream: "https://api.internal.test" };
type Lane = "key" | "session" | "dev" | "bearer";
const uploadLanes: Lane[] = ["key", "session", "dev"];
const lanes: Lane[] = [...uploadLanes, "bearer"];
const bodyCases: Array<{ path: string[]; method: "POST" | "PUT" }> = [
  { path: ["bundles"], method: "POST" },
  { path: ["tasks", "mutate"], method: "POST" },
  { path: ["uploads", "s1", "files", "0"], method: "PUT" },
];
const uploadRoutes: Array<{ path: string[]; method: "POST" | "PUT" }> = [
  { path: ["harnesses", "versions"], method: "POST" },
  { path: ["docs", "images"], method: "POST" },
  { path: ["docs", "videos"], method: "POST" },
  { path: ["skill-overlays"], method: "POST" },
  { path: ["rounds", "r1", "analyses"], method: "POST" },
  { path: ["analyses"], method: "POST" },
  { path: ["uploads", "s1", "files", "0"], method: "PUT" },
];

/** Forward a request through one of the bridge's identity lanes. */
function send(lane: Lane, path: string[], body: BodyInit, fetcher: typeof fetch, identity = "alice", method: "POST" | "PUT" = "POST") {
  const request = new Request(`https://ge.test/api/ge/${path.join("/")}`, {
    method, headers: { origin: configuration.origin }, body, duplex: "half",
  } as RequestInit & { duplex: "half" });
  if (lane === "key") return forwardApiKeyRequest(request, path, configuration, `ge-sk-${identity}`, fetcher);
  if (lane === "session") return forwardAuthenticatedRequest(request, path, configuration, identity, fetcher);
  if (lane === "dev") return forwardDevHeaderRequest(request, path, configuration, identity, fetcher);
  return forwardBearerRequest(request, path, configuration, identity, fetcher);
}

describe("bridge bodies without undocumented limits", () => {
  afterEach(/** Restore timer and mock state. */ () => { vi.useRealTimers(); vi.restoreAllMocks(); });

  it.each(uploadLanes)("forwards three simultaneous uploads for one %s identity", /** Verify the per-identity slot is absent. */ async (lane) => {
    let release!: () => void;
    const gate = new Promise<void>(/** Save the release function. */ (resolve) => { release = resolve; });
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Hold each upstream open. */ async () => {
      await gate;
      return new Response("ok", { status: 201 });
    });
    const calls = [send(lane, ["bundles"], "a", fetcher), send(lane, ["bundles"], "b", fetcher), send(lane, ["bundles"], "c", fetcher)];
    const started = fetcher.mock.calls.length;
    release();
    const responses = await Promise.all(calls);
    expect(started).toBe(3);
    expect(responses.map(/** Read each status. */ (response) => response.status)).toEqual([201, 201, 201]);
  });

  it("forwards seven simultaneous uploads across identity lanes", /** Verify the process-wide slot is absent. */ async () => {
    let release!: () => void;
    const gate = new Promise<void>(/** Save the release function. */ (resolve) => { release = resolve; });
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Hold each upstream open. */ async () => {
      await gate;
      return new Response("ok", { status: 201 });
    });
    const calls = Array.from({ length: 7 }, /** Give every upload its own identity. */ (_, index) => send(uploadLanes[index % uploadLanes.length], ["bundles"], "x", fetcher, `user-${index}`));
    const started = fetcher.mock.calls.length;
    release();
    const responses = await Promise.all(calls);
    expect(started).toBe(7);
    expect(responses.map(/** Read each status. */ (response) => response.status)).toEqual([201, 201, 201, 201, 201, 201, 201]);
  });

  it.each(uploadRoutes)("does not gate $method $path when two uploads are active", /** Check every former upload route. */ async ({ path, method }) => {
    let release!: () => void;
    const gate = new Promise<void>(/** Save the release function. */ (resolve) => { release = resolve; });
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Hold each upstream open. */ async () => {
      await gate;
      return new Response("ok", { status: 201 });
    });
    const calls = [send("key", ["bundles"], "a", fetcher), send("key", ["bundles"], "b", fetcher), send("key", path, "c", fetcher, "alice", method)];
    const started = fetcher.mock.calls.length;
    release();
    const responses = await Promise.all(calls);
    expect(started).toBe(3);
    expect(responses.map(/** Read each status. */ (response) => response.status)).toEqual([201, 201, 201]);
  });

  it.each(lanes.flatMap(/** Cover upload and ordinary mutation bodies. */ (lane) => bodyCases.map(/** Pair the identity and route. */ ({ path, method }) => [lane, path, method] as const)))(
    "%s forwards %s after an idle minute", /** Prove no body is aborted at the old idle deadline. */ async (lane, path, method) => {
      vi.useFakeTimers();
      vi.setSystemTime(0);
      let input!: ReadableStreamDefaultController<Uint8Array>;
      let signal: AbortSignal | undefined;
      let abortedAt: number | undefined;
      const body = new ReadableStream<Uint8Array>({ /** Retain the sender. */ start(controller) { input = controller; } });
      const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Consume the real forwarded stream. */ async (_url, init) => {
        signal = init?.signal ?? undefined;
        signal?.addEventListener("abort", /** Record the exact fake-clock refusal time. */ () => { abortedAt = Date.now(); }, { once: true });
        await new Response(init?.body).arrayBuffer();
        return new Response("ok", { status: 201 });
      });
      const pending = send(lane, [...path], body, fetcher, "alice", method);
      input.enqueue(new Uint8Array([1]));
      await vi.advanceTimersByTimeAsync(61_000);
      if (!signal?.aborted) input.close();
      const response = await pending;
      expect(response.status, `body aborted at ${abortedAt} ms`).toBe(201);
      expect(signal?.aborted).toBe(false);
    },
  );

  it.each(lanes.flatMap(/** Cover upload and ordinary mutation bodies. */ (lane) => bodyCases.map(/** Pair the identity and route. */ ({ path, method }) => [lane, path, method] as const)))(
    "%s forwards %s beyond fifteen active minutes", /** Prove the total deadline does not reject active bodies. */ async (lane, path, method) => {
      vi.useFakeTimers();
      vi.setSystemTime(0);
      let input!: ReadableStreamDefaultController<Uint8Array>;
      let signal: AbortSignal | undefined;
      let abortedAt: number | undefined;
      const body = new ReadableStream<Uint8Array>({ /** Retain the sender. */ start(controller) { input = controller; } });
      const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Consume the real forwarded stream. */ async (_url, init) => {
        signal = init?.signal ?? undefined;
        signal?.addEventListener("abort", /** Record the exact fake-clock refusal time. */ () => { abortedAt = Date.now(); }, { once: true });
        await new Response(init?.body).arrayBuffer();
        return new Response("ok", { status: 201 });
      });
      const pending = send(lane, [...path], body, fetcher, "alice", method);
      input.enqueue(new Uint8Array([1]));
      for (let step = 0; step < 30; step += 1) {
        await vi.advanceTimersByTimeAsync(30_000);
        if (!signal?.aborted && step < 29) input.enqueue(new Uint8Array([1]));
      }
      if (!signal?.aborted) input.close();
      const response = await pending;
      expect(response.status, `body aborted at ${abortedAt} ms`).toBe(201);
      expect(signal?.aborted).toBe(false);
    },
  );
});
