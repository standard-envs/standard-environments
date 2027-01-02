// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  closeEventStreamsForShutdown,
  forwardApiKeyRequest,
  forwardAuthenticatedRequest,
  forwardDevHeaderRequest,
  isUploadRoute,
  presentedApiKey,
  resetEventStreamShutdownForTest,
} from "./api-transport";

const configuration = { origin: "https://ge.test", upstream: "https://api.internal.test" };

/** Make the payload shape AuthKit has already verified before the bridge receives it. */
function tokenExpiringAt(seconds: number) {
  const header = { alg: "RS256", kid: "operator_key" };
  const claims = { iss: "https://api.workos.com/", sub: "user_operator", sid: "session_operator", iat: seconds - 300, exp: seconds };
  return `${Buffer.from(JSON.stringify(header)).toString("base64url")}.${Buffer.from(JSON.stringify(claims)).toString("base64url")}.signature`;
}

describe("authenticated API bridge", () => {
  afterEach(() => {
    resetEventStreamShutdownForTest();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("keeps a pending SSE body alive past the header deadline but cancels on disconnect", async () => {
    vi.useFakeTimers();
    // Node's native AbortSignal.timeout bypasses fake timers; model its clock too.
    vi.spyOn(AbortSignal, "timeout").mockImplementation((milliseconds) => {
      const controller = new AbortController();
      setTimeout(() => controller.abort(new DOMException("Timed out", "TimeoutError")), milliseconds);
      return controller.signal;
    });
    const client = new AbortController();
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
      const body = new ReadableStream<Uint8Array>({ start(controller) { stream = controller; } });
      init!.signal!.addEventListener("abort", () => stream.error(init!.signal!.reason), { once: true });
      return new Response(body, { headers: { "content-type": "text/event-stream" } });
    });
    const response = await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/events", { signal: client.signal }),
      ["events"], configuration, "token", fetcher,
    );
    const reader = response.body!.getReader();
    const pending = reader.read();
    await vi.advanceTimersByTimeAsync(240_001);
    expect(fetcher.mock.calls[0][1]!.signal!.aborted).toBe(false);
    stream.enqueue(new TextEncoder().encode("data: still-running\n\n"));
    expect(new TextDecoder().decode((await pending).value)).toBe("data: still-running\n\n");
    const disconnected = expect(reader.read()).rejects.toMatchObject({ name: "AbortError" });
    client.abort();
    await disconnected;
  });

  it("closes an idle authenticated live stream at its token expiry", /** Check expiry closes an idle stream. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const expiry = Math.floor(Date.now() / 1000) + 60;
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Provide an abortable event stream. */ async (_url, init) => {
      const body = new ReadableStream<Uint8Array>({ /** Retain the upstream stream controller. */ start(controller) { stream = controller; } });
      init!.signal!.addEventListener("abort", /** Propagate abort into the stream. */ () => stream.error(init!.signal!.reason), { once: true });
      return new Response(body, { headers: { "content-type": "text/event-stream" } });
    });
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(expiry), fetcher);
    const reader = response.body!.getReader();
    stream.enqueue(new TextEncoder().encode("event: ready\ndata: []\n\n"));
    expect((await reader.read()).done).toBe(false);
    await vi.advanceTimersByTimeAsync(59_999);
    expect(new TextDecoder().decode((await reader.read()).value)).toContain("event: expiring\n");
    const closed = reader.read();
    expect(fetcher.mock.calls[0][1]!.signal!.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(fetcher.mock.calls[0][1]!.signal!.aborted).toBe(true);
    expect((await closed).done).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("announces expiry once before the live credential is aborted", /** Check the notice precedes the credential deadline. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const expiry = Math.floor(Date.now() / 1000) + 60;
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply an abortable live stream. */ async (_url, init) => {
      const body = new ReadableStream<Uint8Array>({ /** Retain the stream controller. */ start(controller) { stream = controller; } });
      init!.signal!.addEventListener("abort", /** Forward the credential deadline. */ () => stream.error(init!.signal!.reason), { once: true });
      return new Response(body, { headers: { "content-type": "text/event-stream" } });
    });
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(expiry), fetcher);
    const reader = response.body!.getReader();
    const received = vi.fn();
    const frame = reader.read().then(/** Record receipt before returning the frame. */ (result) => { received(); return result; });
    await vi.advanceTimersByTimeAsync(59_999);
    expect(received).toHaveBeenCalledOnce();
    expect(new TextDecoder().decode((await frame).value)).toBe(`event: expiring\ndata: ${expiry * 1000}\n\n`);
    expect(fetcher.mock.calls[0][1]!.signal!.aborted).toBe(false);
    const closed = reader.read();
    await vi.advanceTimersByTimeAsync(1);
    expect(fetcher.mock.calls[0][1]!.signal!.aborted).toBe(true);
    expect((await closed).done).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("closes an authenticated live stream cleanly on upstream socket termination", /** Avoid destroying HTTP/2 framing when upstream drops mid-stream. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const expiry = Math.floor(Date.now() / 1000) + 60;
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply a live stream whose upstream drops. */ async () => {
      const body = new ReadableStream<Uint8Array>({ /** Capture the upstream controller. */ start(controller) { stream = controller; } });
      return new Response(body, { headers: { "content-type": "text/event-stream" } });
    });
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(expiry), fetcher);
    const reader = response.body!.getReader();
    stream.enqueue(new TextEncoder().encode("event: ready\ndata: []\n\n"));
    expect((await reader.read()).done).toBe(false);
    const eof = reader.read();
    stream.error(new TypeError("terminated"));
    expect((await eof).done).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("closes a generic SSE stream cleanly on upstream socket termination", /** Keep non-live SSE routes consistent with /live/stream. */ async () => {
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply a trial SSE stream whose upstream drops. */ async () => {
      const body = new ReadableStream<Uint8Array>({ /** Capture the upstream controller. */ start(controller) { stream = controller; } });
      return new Response(body, { headers: { "content-type": "text/event-stream" } });
    });
    const response = await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/trials/t-1/stream"), ["trials", "t-1", "stream"], configuration, "token", fetcher,
    );
    const reader = response.body!.getReader();
    stream.enqueue(new TextEncoder().encode("event: state\ndata: {}\n\n"));
    expect((await reader.read()).done).toBe(false);
    const eof = reader.read();
    stream.error(new TypeError("terminated"));
    expect((await eof).done).toBe(true);
  });

  it("closes active SSE streams cleanly on process shutdown and cleans up signal listeners", /** Prevent SIGKILL during rolling swaps by draining open SSE responses. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const expiry = Math.floor(Date.now() / 1000) + 60;
    const beforeListeners = process.listenerCount("SIGTERM");
    const cancels = [vi.fn(), vi.fn()];
    let call = 0;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply two idle SSE streams with cancel spies. */ async () => {
      const cancel = cancels[call++];
      return new Response(new ReadableStream<Uint8Array>({ cancel }), { headers: { "content-type": "text/event-stream" } });
    });
    const liveResponse = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(expiry), fetcher);
    const trialResponse = await forwardDevHeaderRequest(new Request("https://ge.test/api/ge/trials/t-1/stream"), ["trials", "t-1", "stream"], configuration, "dev-admin", fetcher);
    expect(process.listenerCount("SIGTERM")).toBe(beforeListeners + 1);
    const liveReader = liveResponse.body!.getReader();
    const trialReader = trialResponse.body!.getReader();
    const liveEof = liveReader.read();
    const trialEof = trialReader.read();
    closeEventStreamsForShutdown();
    expect((await liveEof).done).toBe(true);
    expect((await trialEof).done).toBe(true);
    expect(cancels[0]).toHaveBeenCalledOnce();
    expect(cancels[1]).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
    expect(process.listenerCount("SIGTERM")).toBe(beforeListeners);
  });

  it("closes a new SSE stream immediately once process shutdown has started", /** Avoid wedging server.close() on late SSE requests. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const expiry = Math.floor(Date.now() / 1000) + 60;
    const cancel = vi.fn();
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(new ReadableStream<Uint8Array>({ cancel }), { headers: { "content-type": "text/event-stream" } }),
    );
    closeEventStreamsForShutdown();
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(expiry), fetcher);
    expect((await response.body!.getReader().read()).done).toBe(true);
    expect(cancel).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("errors a new non-SSE stream immediately once process shutdown has started", /** Keep late truncated non-SSE bodies from looking complete during drain. */ async () => {
    const beforeListeners = process.listenerCount("SIGTERM");
    const cancel = vi.fn();
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(new ReadableStream<Uint8Array>({ cancel }), { headers: { "content-type": "text/plain" } }),
    );
    closeEventStreamsForShutdown();
    const response = await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/artifacts/1"), ["artifacts", "1"], configuration, "token", fetcher,
    );
    await expect(response.body!.getReader().read()).rejects.toThrow("Proxied response interrupted by server shutdown");
    expect(cancel).toHaveBeenCalledOnce();
    expect(process.listenerCount("SIGTERM")).toBe(beforeListeners);
  });

  it("errors a non-SSE proxied response body on shutdown and cancels upstream", /** Avoid turning a cut-off non-SSE body into clean-looking EOF. */ async () => {
    const beforeListeners = process.listenerCount("SIGTERM");
    const cancel = vi.fn();
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(new ReadableStream<Uint8Array>({ cancel }), { headers: { "content-type": "text/plain" } }),
    );
    const response = await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/artifacts/1"), ["artifacts", "1"], configuration, "token", fetcher,
    );
    expect(process.listenerCount("SIGTERM")).toBe(beforeListeners + 1);
    closeEventStreamsForShutdown();
    expect(cancel).toHaveBeenCalledOnce();
    await expect(response.body!.getReader().read()).rejects.toThrow();
    expect(process.listenerCount("SIGTERM")).toBe(beforeListeners);
  });

  it("errors a non-SSE proxied response body on upstream termination", /** Keep upstream failures visible to non-SSE clients. */ async () => {
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply a non-SSE body whose upstream drops. */ async () => {
      const body = new ReadableStream<Uint8Array>({ /** Capture the upstream controller. */ start(controller) { stream = controller; } });
      return new Response(body, { headers: { "content-type": "application/json" } });
    });
    const response = await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/artifacts/1"), ["artifacts", "1"], configuration, "token", fetcher,
    );
    const reader = response.body!.getReader();
    stream.enqueue(new TextEncoder().encode("part"));
    expect((await reader.read()).done).toBe(false);
    const failed = reader.read();
    stream.error(new TypeError("terminated"));
    await expect(failed).rejects.toThrow("terminated");
  });

  it("errors a non-SSE proxied response body on client abort", /** Keep client-aborted non-SSE transfers failed rather than clean EOF. */ async () => {
    const beforeListeners = process.listenerCount("SIGTERM");
    const client = new AbortController();
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Propagate client abort to the non-SSE upstream body. */ async (_url, init) => {
      const body = new ReadableStream<Uint8Array>({ /** Error the upstream body when the request aborts. */ start(controller) {
        init!.signal!.addEventListener("abort", /** End the upstream with the abort reason. */ () => controller.error(init!.signal!.reason), { once: true });
      } });
      return new Response(body, { headers: { "content-type": "application/json" } });
    });
    const response = await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/artifacts/1", { signal: client.signal }), ["artifacts", "1"], configuration, "token", fetcher,
    );
    const failed = response.body!.getReader().read();
    client.abort(new DOMException("client gone", "AbortError"));
    await expect(failed).rejects.toMatchObject({ name: "AbortError" });
    expect(process.listenerCount("SIGTERM")).toBe(beforeListeners);
  });

  it("sends each credential's own expiry in its handover notice", /** Each token needs a distinct handover identity. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const now = Math.floor(Date.now() / 1000);
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply an idle live stream. */ async () =>
      new Response(new ReadableStream(), { headers: { "content-type": "text/event-stream" } }));
    /** Open a stream for the given credential expiry. */
    const open = async (expiry: number) => (await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(expiry), fetcher,
    )).body!.getReader();
    const first = await open(now + 60);
    const second = await open(now + 90);
    const firstNotice = first.read();
    const secondNotice = second.read();
    await vi.advanceTimersByTimeAsync(40_000);
    const firstFrame = new TextDecoder().decode((await firstNotice).value);
    expect(firstFrame).toBe(`event: expiring\ndata: ${(now + 60) * 1000}\n\n`);
    await first.cancel();
    await vi.advanceTimersByTimeAsync(30_000);
    const secondFrame = new TextDecoder().decode((await secondNotice).value);
    expect(secondFrame).toBe(`event: expiring\ndata: ${(now + 90) * 1000}\n\n`);
    expect(secondFrame).not.toBe(firstFrame);
    await second.cancel();
  });

  it("releases the live deadline on disconnect, body cancellation, and normal EOF", /** Check each stream termination clears its deadline. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const token = tokenExpiringAt(Math.floor(Date.now() / 1000) + 60);
    const client = new AbortController();
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Provide an abortable event stream. */ async (_url, init) => {
      const body = new ReadableStream<Uint8Array>({ /** Retain the upstream stream controller. */ start(controller) { stream = controller; } });
      init!.signal!.addEventListener("abort", /** Propagate abort into the stream. */ () => stream.error(init!.signal!.reason), { once: true });
      return new Response(body, { headers: { "content-type": "text/event-stream" } });
    });
    /** Open an authenticated live stream with an optional client signal. */
    const open = (signal?: AbortSignal) => forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream", { signal }), ["live", "stream"], configuration, token, fetcher);
    let response = await open(client.signal);
    expect(vi.getTimerCount()).toBe(2);
    client.abort();
    expect(vi.getTimerCount()).toBe(0);
    await expect(response.body!.cancel()).rejects.toMatchObject({ name: "AbortError" });
    response = await open();
    const reader = response.body!.getReader();
    await reader.cancel();
    expect(vi.getTimerCount()).toBe(0);
    response = await open();
    const last = response.body!.getReader();
    stream.close();
    expect((await last.read()).done).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("places the expiry notice between SSE frames even when the upstream splits one", /** Check a notice cannot split an upstream frame. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply a controllable live stream. */ async () => new Response(new ReadableStream({
      /** Retain the stream controller. */ start(controller) { stream = controller; },
    }), { headers: { "content-type": "text/event-stream" } }));
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(Math.floor(Date.now() / 1000) + 60), fetcher);
    const reader = response.body!.getReader();
    const first = reader.read();
    stream.enqueue(new TextEncoder().encode("data: partial\r"));
    await vi.advanceTimersByTimeAsync(59_000);
    stream.enqueue(new TextEncoder().encode("\n\r\n"));
    expect(new TextDecoder().decode((await first).value)).toBe("data: partial\r\n\r\n");
    expect(new TextDecoder().decode((await reader.read()).value)).toContain("event: expiring\n");
    await reader.cancel();
  });

  it("keeps a frame arriving after an idle expiry notice intact", /** Check an idle notice precedes the next full frame. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply a controllable live stream. */ async () => new Response(new ReadableStream({
      /** Retain the stream controller. */ start(controller) { stream = controller; },
    }), { headers: { "content-type": "text/event-stream" } }));
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(Math.floor(Date.now() / 1000) + 60), fetcher);
    const reader = response.body!.getReader();
    const notice = reader.read();
    await vi.advanceTimersByTimeAsync(40_000);
    expect(new TextDecoder().decode((await notice).value)).toContain("event: expiring\n");
    const change = reader.read();
    stream.enqueue(new TextEncoder().encode("data: [\"job:a\"]\n\n"));
    expect(new TextDecoder().decode((await change).value)).toBe("data: [\"job:a\"]\n\n");
    await reader.cancel();
  });

  it("delivers a frame split across four upstream chunks", /** Check partial chunks are read until a frame is complete. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Supply a controllable live stream. */ async () => new Response(new ReadableStream({
      /** Retain the stream controller. */ start(controller) { stream = controller; },
    }), { headers: { "content-type": "text/event-stream" } }));
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, tokenExpiringAt(Math.floor(Date.now() / 1000) + 60), fetcher);
    const reader = response.body!.getReader();
    const received = vi.fn();
    void reader.read().then(received);
    for (const part of ["event: rea", "dy\nda", "ta: []", "\n\n"]) {
      stream.enqueue(new TextEncoder().encode(part));
      await vi.advanceTimersByTimeAsync(0);
    }
    expect(received).toHaveBeenCalledOnce();
    expect(new TextDecoder().decode(received.mock.calls[0][0].value)).toBe("event: ready\ndata: []\n\n");
    await reader.cancel();
  });

  it("clears the live deadline when headers fail or the client leaves before them", /** Check failed or cancelled headers clear the deadline. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const token = tokenExpiringAt(Math.floor(Date.now() / 1000) + 60);
    const refused = vi.fn<typeof fetch>().mockResolvedValue(new Response("no", { status: 401 }));
    expect((await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, token, refused)).status).toBe(401);
    expect(vi.getTimerCount()).toBe(0);
    const client = new AbortController();
    const waiting = vi.fn<typeof fetch>().mockImplementation(/** Hold headers until the upstream aborts. */ (_url, init) => new Promise(/** Reject the waiting request on abort. */ (_resolve, reject) => {
      init!.signal!.addEventListener("abort", /** Forward the abort reason. */ () => reject(init!.signal!.reason), { once: true });
    }));
    const pending = forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream", { signal: client.signal }), ["live", "stream"], configuration, token, waiting);
    client.abort();
    expect((await pending).status).toBe(502);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("limits the expiry deadline to authenticated live streams", /** Check other request types do not gain this deadline. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const token = tokenExpiringAt(Math.floor(Date.now() / 1000) + 60);
    const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Return an ordinary upstream response. */ async () => new Response("ok"));
    await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/tasks"), ["tasks"], configuration, token, fetcher);
    await forwardApiKeyRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, token, fetcher);
    await forwardDevHeaderRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, "dev-admin", fetcher);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetcher.mock.calls.every(/** Check that each upstream signal stays live. */ (call) => !call[1]!.signal!.aborted)).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("rejects a live session without a usable bounded expiry before forwarding", /** Check invalid expiry never reaches the upstream. */ async () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-05T12:00:00Z"));
    const fetcher = vi.fn<typeof fetch>();
    for (const token of ["invalid", tokenExpiringAt(Math.floor(Date.now() / 1000)), tokenExpiringAt(Math.floor(Date.now() / 1000) + 3_000_000)]) {
      const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/live/stream"), ["live", "stream"], configuration, token, fetcher);
      expect(response.status).toBe(401);
    }
    expect(fetcher).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("times out an upstream that never returns response headers", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn<typeof fetch>().mockImplementation((_url, init) => new Promise((_resolve, reject) => {
      init!.signal!.addEventListener("abort", () => reject(init!.signal!.reason), { once: true });
    }));
    const response = forwardAuthenticatedRequest(new Request("https://ge.test/"), ["events"], configuration, "token", fetcher);
    await vi.advanceTimersByTimeAsync(239_999);
    expect(fetcher.mock.calls[0][1]!.signal!.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect((await response).status).toBe(502);
    expect(fetcher.mock.calls[0][1]!.signal!.reason.name).toBe("TimeoutError");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("propagates client cancellation while waiting for headers and clears the timer", async () => {
    vi.useFakeTimers();
    const client = new AbortController();
    const fetcher = vi.fn<typeof fetch>().mockImplementation((_url, init) => new Promise((_resolve, reject) => {
      init!.signal!.addEventListener("abort", () => reject(init!.signal!.reason), { once: true });
    }));
    const response = forwardAuthenticatedRequest(new Request("https://ge.test/", { signal: client.signal }), ["events"], configuration, "token", fetcher);
    client.abort();
    expect((await response).status).toBe(502);
    expect(fetcher.mock.calls[0][1]!.signal!.reason.name).toBe("AbortError");
    expect(vi.getTimerCount()).toBe(0);
  });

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

  it("preserves source download attachment and content-sniffing protection", /** Verify downloads retain attachment and nosniff headers through the bridge. */ async () => {
    const bytes = new Uint8Array([0, 255, 42]);
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(bytes, { headers: {
      "content-type": "application/octet-stream",
      "content-disposition": "attachment; filename=source.bin",
      "x-content-type-options": "nosniff",
    } }));
    const response = await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/harnesses/versions/id/file?path=source.bin&raw=true"),
      ["harnesses", "versions", "id", "file"], configuration, "token", fetcher,
    );
    expect(response.headers.get("content-type")).toBe("application/octet-stream");
    expect(response.headers.get("content-disposition")).toBe("attachment; filename=source.bin");
    expect(response.headers.get("x-content-type-options")).toBe("nosniff");
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(bytes);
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
    const request = new Request("https://ge.test/", { method: "POST", headers: { origin: configuration.origin, "content-length": String(258 * 1024 * 1024) } });
    expect((await forwardAuthenticatedRequest(request, ["custom-benchmarks"], configuration, "token", fetcher)).status).toBe(413);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("refuses a streamed body that exceeds the cap without buffering it (CodeRabbit, PR 239)", async () => {
    const chunk = new Uint8Array(1024 * 1024);
    let sent = 0;
    const body = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (sent >= 258) { controller.close(); return; }
        sent += 1;
        controller.enqueue(chunk);
      },
    });
    const fetcher = vi.fn<typeof fetch>(async (_url, init) => {
      const reader = (init?.body as ReadableStream<Uint8Array>).getReader();
      while (!(await reader.read()).done) { /* drain like a real upstream */ }
      return new Response(null, { status: 202 });
    });
    const request = new Request("https://ge.test/", { method: "POST", headers: { origin: configuration.origin }, body, duplex: "half" } as RequestInit);
    const response = await forwardAuthenticatedRequest(request, ["custom-benchmarks"], configuration, "token", fetcher);
    expect(response.status).toBe(413);
    expect(sent).toBeLessThan(258 + 2);
  });

  it.each([forwardAuthenticatedRequest, forwardDevHeaderRequest])("streams same-origin State Items saves up to 16 MiB with %p", async (forward) => {
    const path = ["refinement", "eval-artifacts", "state-items", "demo.v1", "save"];
    const url = `https://ge.test/api/ge/${path.join("/")}?request_id=92869790-1d58-4e0b-aa69-8b696977a42c`;
    const limit = 16 * 1024 ** 2;
    const chunk = new Uint8Array(1024 ** 2);
    const fetcher = vi.fn<typeof fetch>(async (target, init) => {
      expect(String(target)).toBe(url.replace("https://ge.test/api/ge", configuration.upstream));
      expect(new Headers(init?.headers).get("content-type")).toBe("application/gzip");
      let size = 0;
      const reader = (init?.body as ReadableStream<Uint8Array>).getReader();
      for (let part = await reader.read(); !part.done; part = await reader.read()) {
        size += part.value.byteLength;
      }
      return Response.json({ size });
    });
    /** Send a declared-length request or a stream of 16 chunks and an optional excess byte. */
    const send = (origin: string, declared?: number, excess = false) => {
      let sent = 0;
      const body = new ReadableStream<Uint8Array>({
        /** Supply each chunk as the bridge reads it. */
        pull(controller) {
          if (sent < 16) controller.enqueue(chunk);
          else if (sent === 16 && excess) controller.enqueue(new Uint8Array(1));
          else controller.close();
          sent += 1;
        },
      });
      const request = new Request(url, {
        method: "POST", duplex: "half", body,
        headers: { origin, "content-type": "application/gzip", ...(declared === undefined ? {} : { "content-length": String(declared) }) },
      } as RequestInit);
      return forward(request, path, configuration, "test-identity", fetcher);
    };

    expect((await send("https://other.test")).status).toBe(403);
    expect((await send(configuration.origin, limit + 1)).status).toBe(413);
    expect(fetcher).not.toHaveBeenCalled();
    const accepted = await send(configuration.origin);
    expect(accepted.status).toBe(200);
    expect(await accepted.json()).toEqual({ size: limit });
    expect((await send(configuration.origin, undefined, true)).status).toBe(413);
  }, 3000);

  it("forwards a task bundle or an analysis of any size, which the API limits by what it unpacks to", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => new Response(null, { status: 202 }));
    const paths = [["bundles"], ["bundles", "start-sheet"], ["analyses"], ["rounds", "r1", "analyses"]];
    for (const path of paths) {
      const request = () => new Request("https://ge.test/", { method: "POST", headers: { origin: configuration.origin, "content-length": String(3 * 1024 ** 3) } });
      expect((await forwardAuthenticatedRequest(request(), path, configuration, "token", fetcher)).status).toBe(202);
      expect((await forwardDevHeaderRequest(request(), path, configuration, "dev-user", fetcher)).status).toBe(202);
    }
    expect(fetcher).toHaveBeenCalledTimes(2 * paths.length);
  });
});

describe("dev-header bridge (ticket 403)", () => {
  it("forwards X-Dev-User server-side, never the browser's own header", async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response("{}", { headers: { "content-type": "application/json" } }));
    const request = new Request("https://ge.test/api/ge/tasks?mine=true", {
      headers: { "X-Dev-User": "dev-admin", Cookie: "ge-dev-user=dev-admin" },
    });
    const response = await forwardDevHeaderRequest(request, ["tasks"], configuration, "dev-lab", fetcher);
    const [url, init] = fetcher.mock.calls[0];
    expect(String(url)).toBe("https://api.internal.test/tasks?mine=true");
    // The forwarded value is the server-resolved `dev-lab`, not the browser's forged `dev-admin`.
    expect(Object.fromEntries(new Headers(init?.headers))).toEqual({ "x-dev-user": "dev-lab" });
    expect(response.status).toBe(200);
  });

  it("refuses to forward with no dev identity selected", async () => {
    const fetcher = vi.fn<typeof fetch>();
    const response = await forwardDevHeaderRequest(new Request("https://ge.test/"), ["tasks"], configuration, "", fetcher);
    expect(response.status).toBe(400);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("rejects mutation from a disallowed origin before forwarding", async () => {
    const fetcher = vi.fn<typeof fetch>();
    const request = new Request("https://ge.test/api/ge/tasks", { method: "POST", headers: { origin: "https://attacker.test" } });
    expect((await forwardDevHeaderRequest(request, ["tasks"], configuration, "dev-admin", fetcher)).status).toBe(403);
    expect(fetcher).not.toHaveBeenCalled();
  });
});

describe("API-key bridge (TM-01)", () => {
  afterEach(() => { vi.unstubAllEnvs(); });

  it.each([
    ["Bearer ge-sk-0123456789ab.secret", "ge-sk-0123456789ab.secret"],
    ["Bearer eyJhbGciOi.jwt.token", null],
    ["Basic ge-sk-0123456789ab.secret", null],
    ["Bearer ge-sk-", null],
    ["", null],
  ])("reads only a ge-sk bearer from %j", (header, key) => {
    const request = new Request("https://ge.test/api/ge/tasks", { headers: header ? { authorization: header } : {} });
    expect(presentedApiKey(request)).toBe(key);
  });

  it("recognises a key under any SPEC 402 prefix, with no web setting to keep in step", () => {
    const request = (header: string) => new Request("https://ge.test/", { headers: { authorization: header } });
    expect(presentedApiKey(request("Bearer acme-sk-0123456789ab.secret"))).toBe("acme-sk-0123456789ab.secret");
    expect(presentedApiKey(request("bearer ge-sk-0123456789ab.secret"))).toBe("ge-sk-0123456789ab.secret");
    expect(presentedApiKey(request("BEARER ge-sk-0123456789ab.secret"))).toBe("ge-sk-0123456789ab.secret");
    expect(presentedApiKey(request("Bearer acme-sk-abc.def"))).toBeNull();
    expect(presentedApiKey(request("Bearer eyJhbGci.eyJzdWIi.c2ln"))).toBeNull();
  });

  it("keeps an upload open through an idle minute and fifteen minutes of sending", async () => {
    vi.useFakeTimers();
    try {
      let push!: ReadableStreamDefaultController<Uint8Array>;
      const upload = new ReadableStream<Uint8Array>({ start(controller) { push = controller; } });
      let signal: AbortSignal | undefined;
      const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
        signal = init?.signal ?? undefined;
        await new Response(init?.body).arrayBuffer();
        return new Response("{}", { status: 201 });
      });
      const request = new Request("https://ge.test/api/ge/bundles", {
        method: "POST", headers: { authorization: "Bearer ge-sk-0123456789ab.secret" }, body: upload, duplex: "half",
      } as RequestInit & { duplex: "half" });
      const pending = forwardApiKeyRequest(request, ["bundles"], configuration, "ge-sk-0123456789ab.secret", fetcher);
      push.enqueue(new Uint8Array(8));
      await vi.advanceTimersByTimeAsync(61_000);
      expect(signal?.aborted).toBe(false);
      push.enqueue(new Uint8Array(8));
      await vi.advanceTimersByTimeAsync(15 * 60_000);
      expect(signal?.aborted).toBe(false);
      push.close();
      expect((await pending).status).toBe(201);
    } finally {
      vi.useRealTimers();
    }
  });

  it("forwards harness, MCP, bundle, and video uploads together", async () => {
    const holds: Array<() => void> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => {
      await new Promise<void>((resolve) => holds.push(resolve));
      return new Response("{}", { status: 201 });
    });
    /** Forward one API-key upload of this path. */
    const upload = (path: string[]) => forwardApiKeyRequest(
      new Request(`https://ge.test/api/ge/${path.join("/")}`, {
        method: "POST", headers: { authorization: "Bearer ge-sk-0123456789ab.secret" }, body: "x",
      }),
      path, configuration, "ge-sk-0123456789ab.secret", fetcher,
    );
    const pending = [
      upload(["skill-overlays"]),
      upload(["rounds", "4f0c", "analyses"]),
      upload(["bundles"]),
      upload(["harnesses", "versions"]),
      upload(["mcp-catalog", "servers"]),
      upload(["docs", "videos"]),
    ];
    await vi.waitFor(() => expect(holds).toHaveLength(pending.length));
    holds.forEach((release) => release());
    expect((await Promise.all(pending)).every((response) => response.status === 201)).toBe(true);
  });

  it("forwards a third concurrent upload from the same key", async () => {
    const holds: Array<() => void> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => {
      await new Promise<void>((resolve) => holds.push(resolve));
      return new Response("{}", { status: 201 });
    });
    /** Forward one API-key bundle upload. */
    const upload = () => forwardApiKeyRequest(
      new Request("https://ge.test/api/ge/bundles", {
        method: "POST", headers: { authorization: "Bearer ge-sk-0123456789ab.secret" }, body: "x",
      }),
      ["bundles"], configuration, "ge-sk-0123456789ab.secret", fetcher,
    );
    const pending = [upload(), upload(), upload()];
    await vi.waitFor(() => expect(holds).toHaveLength(3));
    holds.forEach((release) => release());
    expect((await Promise.all(pending)).map((response) => response.status)).toEqual([201, 201, 201]);
  });

  it("forwards more than two uploads on one session and more than six in all", async () => {
    const holds: Array<() => void> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => {
      await new Promise<void>((resolve) => holds.push(resolve));
      return new Response("{}", { status: 201 });
    });
    /** A bundle request carrying these headers. */
    const bundle = (headers: Record<string, string>) => new Request("https://ge.test/api/ge/bundles", {
      method: "POST", headers, body: "x",
    });
    /** Forward one session-lane bundle upload. */
    const sessionUpload = (token: string) => forwardAuthenticatedRequest(
      bundle({ origin: "https://ge.test" }), ["bundles"], configuration, token, fetcher,
    );
    /** Forward one API-key bundle upload. */
    const keyUpload = () => forwardApiKeyRequest(
      bundle({ authorization: "Bearer ge-sk-0123456789ab.secret" }),
      ["bundles"], configuration, "ge-sk-0123456789ab.secret", fetcher,
    );
    /** Forward one dev-header harness upload. */
    const devUpload = () => forwardDevHeaderRequest(
      bundle({ origin: "https://ge.test" }), ["harnesses", "versions"], configuration, "dev-user", fetcher,
    );
    const pending = [
      sessionUpload("session-a"), sessionUpload("session-a"), sessionUpload("session-a"),
      keyUpload(), keyUpload(), keyUpload(),
      devUpload(), devUpload(), devUpload(),
    ];
    await vi.waitFor(() => expect(holds).toHaveLength(pending.length));
    holds.forEach((release) => release());
    expect((await Promise.all(pending)).every((response) => response.status === 201)).toBe(true);
  });

  it("forwards a third round-analysis upload while two are in flight", async () => {
    const holds: Array<() => void> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => {
      await new Promise<void>((resolve) => holds.push(resolve));
      return new Response("{}", { status: 201 });
    });
    /** Forward one API-key round-analysis upload. */
    const analysis = () => forwardApiKeyRequest(
      new Request("https://ge.test/api/ge/rounds/r-1/analyses", {
        method: "POST", headers: { authorization: "Bearer ge-sk-0123456789ab.secret" }, body: "x",
      }),
      ["rounds", "r-1", "analyses"], configuration, "ge-sk-0123456789ab.secret", fetcher,
    );
    const pending = [analysis(), analysis(), analysis()];
    await vi.waitFor(() => expect(holds).toHaveLength(3));
    holds.forEach((release) => release());
    expect((await Promise.all(pending)).every((response) => response.status === 201)).toBe(true);
  });

  it("keeps an unverified key's body small on every route but an upload", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
      await new Response(init?.body).arrayBuffer();
      return new Response("{}", { status: 200 });
    });
    /** An API-key request of *bytes* bytes to *path*; *length* sets whether it declares its length. */
    const send = (path: string[], bytes: number, length = true, method = "POST") => forwardApiKeyRequest(
      new Request(`https://ge.test/api/ge/${path.join("/")}`, {
        method,
        headers: {
          authorization: "Bearer ge-sk-0123456789ab.secret",
          ...(length ? { "content-length": String(bytes) } : {}),
        },
        body: new Uint8Array(bytes),
      }),
      path, configuration, "ge-sk-0123456789ab.secret", fetcher,
    );
    const pack = ["refinement", "eval-artifacts", "state-packs", "demo.v1", "save"];
    expect((await send(pack, 16 * 1024 ** 2)).status).toBe(200);
    expect((await send(pack, 16 * 1024 ** 2 + 1)).status).toBe(413);
    expect((await send(pack, 16 * 1024 ** 2 + 1, false)).status).toBe(413);
    expect((await send(pack, 2 * 1024 ** 2, true, "PUT")).status).toBe(413);
    expect((await send([...pack.slice(0, -1), "delete"], 2 * 1024 ** 2)).status).toBe(413);
    const trust = ["tasks", "00000000-0000-0000-0000-000000000001", "trust"];
    expect((await send(trust, 2 * 1024 * 1024)).status).toBe(413);
    expect((await send(trust, 2 * 1024 * 1024, false)).status).toBe(413);
    expect((await send(trust, 4096)).status).toBe(200);
    expect((await send(["harnesses", "versions"], 12 * 1024 * 1024)).status).toBe(200);
    expect((await send(["harnesses", "versions"], 33 * 1024 * 1024)).status).toBe(200);
    expect((await send(["harnesses", "versions"], 33 * 1024 * 1024, false)).status).toBe(200);
    expect((await send(["bundles"], 2 * 1024 * 1024)).status).toBe(200);
    expect((await send(["skill-overlays"], 2 * 1024 * 1024)).status).toBe(200);
    // An upload session's file, which a local store takes through the API, streams as an
    // upload; its file list does not, so `se push` packs a task whose list is larger.
    const file = ["uploads", "s1", "files", "3"];
    expect((await send(file, 2 * 1024 * 1024, true, "PUT")).status).toBe(200);
    expect((await send(file, 2 * 1024 * 1024, true, "POST")).status).toBe(413);
    expect((await send(["uploads"], 2 * 1024 * 1024)).status).toBe(413);
    expect((await send(["uploads", "s1", "finalize"], 2 * 1024 * 1024)).status).toBe(413);
    // One step holding an image can pass 1 MiB, and a sender may not skip a step.
    const batches = ["workflows", "w1", "batches"];
    expect((await send(batches, 2 * 1024 * 1024)).status).toBe(200);
    expect((await send(batches, 64 * 1024 * 1024)).status).toBe(200);
    expect((await send(batches, 64 * 1024 * 1024 + 1)).status).toBe(413);
    expect((await send(batches, 64 * 1024 * 1024 + 1, false)).status).toBe(413);
    expect((await send(["workflows", "w1", "end"], 2 * 1024 * 1024)).status).toBe(413);
  });

  it("holds an upload session's file list to 1 MiB on the sign-in lanes too", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
      await new Response(init?.body).arrayBuffer();
      return new Response("{}", { status: 200 });
    });
    const request = (path: string[], bytes: number, length: boolean) => new Request(`https://ge.test/api/ge/${path.join("/")}`, {
      method: "POST",
      headers: { origin: configuration.origin, ...(length ? { "content-length": String(bytes) } : {}) },
      body: new Uint8Array(bytes),
    });
    const lanes = [
      (path: string[], bytes: number, length = true) => forwardAuthenticatedRequest(request(path, bytes, length), path, configuration, "token", fetcher),
      (path: string[], bytes: number, length = true) => forwardDevHeaderRequest(request(path, bytes, length), path, configuration, "dev-user", fetcher),
    ];
    for (const send of lanes) {
      expect((await send(["uploads"], 2 * 1024 * 1024)).status).toBe(413);
      expect((await send(["uploads"], 2 * 1024 * 1024, false)).status).toBe(413);
      expect((await send(["uploads"], 1024 * 1024)).status).toBe(200);
      // Only the list is held to it: a browser's other bodies keep the lane's own cap.
      expect((await send(["custom-benchmarks"], 2 * 1024 * 1024)).status).toBe(200);
    }
  });

  it("lets a session's file be as large as a task's unpacked cap, and a packed upload any size", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => new Response("{}", { status: 200 }));
    // Only the declared length is checked up front, so no body of that size is built here.
    /** A request that only declares a body of *bytes* bytes, which is all the up-front length check reads. */
    const declare = (path: string[], method: string, bytes: number) => forwardApiKeyRequest(
      new Request(`https://ge.test/api/ge/${path.join("/")}`, {
        method, headers: { authorization: "Bearer ge-sk-0123456789ab.secret", "content-length": String(bytes) }, body: "x",
      }),
      path, configuration, "ge-sk-0123456789ab.secret", fetcher,
    );
    const GIB = 1024 ** 3;
    expect((await declare(["uploads", "s1", "files", "3"], "PUT", 2 * GIB)).status).toBe(200);
    expect((await declare(["uploads", "s1", "files", "3"], "PUT", 2 * GIB + 1)).status).toBe(413);
    expect((await declare(["bundles"], "POST", 3 * GIB)).status).toBe(200);
  });

  it("forwards a third upload-session file while two are in flight", async () => {
    const holds: Array<() => void> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => {
      await new Promise<void>((resolve) => holds.push(resolve));
      return new Response(null, { status: 204 });
    });
    /** A PUT of one file to upload session s1, forwarded with an API key. */
    const file = () => forwardApiKeyRequest(
      new Request("https://ge.test/api/ge/uploads/s1/files/0", {
        method: "PUT", headers: { authorization: "Bearer ge-sk-0123456789ab.secret" }, body: "x",
      }),
      ["uploads", "s1", "files", "0"], configuration, "ge-sk-0123456789ab.secret", fetcher,
    );
    const pending = [file(), file(), file()];
    await vi.waitFor(() => expect(holds).toHaveLength(3));
    holds.forEach((release) => release());
    expect((await Promise.all(pending)).every((response) => response.status === 204)).toBe(true);
  });

  it("leaves other API-key mutations alone while uploads are in flight", async () => {
    const holds: Array<() => void> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url) => {
      if (String(url).endsWith("/bundles")) await new Promise<void>((resolve) => holds.push(resolve));
      return new Response("{}", { status: 200 });
    });
    const call = (path: string[]) => forwardApiKeyRequest(
      new Request(`https://ge.test/api/ge/${path.join("/")}`, {
        method: "POST", headers: { authorization: "Bearer ge-sk-0123456789ab.secret" }, body: "{}",
      }),
      path, configuration, "ge-sk-0123456789ab.secret", fetcher,
    );
    const uploads = [call(["bundles"]), call(["bundles"])];
    await vi.waitFor(() => expect(holds).toHaveLength(2));
    expect((await call(["tasks", "t-1", "trust"])).status).toBe(200);
    holds.forEach((release) => release());
    await Promise.all(uploads);
  });

  it("forwards a CLI upload without a browser origin, with only the presented key", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
      const headers = new Headers(init?.headers);
      expect(headers.get("authorization")).toBe("Bearer ge-sk-0123456789ab.secret");
      expect(headers.get("cookie")).toBeNull();
      expect(await new Response(init?.body).text()).toBe("upload");
      return new Response("{}", { status: 201 });
    });
    const request = new Request("https://ge.test/api/ge/bundles", {
      method: "POST", headers: { authorization: "Bearer ge-sk-0123456789ab.secret", cookie: "x=1" }, body: "upload",
    });
    const response = await forwardApiKeyRequest(request, ["bundles"], configuration, "ge-sk-0123456789ab.secret", fetcher);
    expect(response.status).toBe(201);
    expect(String(fetcher.mock.calls[0][0])).toBe("https://api.internal.test/bundles");
  });

  it("starts the response deadline only once a slow upload has been sent", async () => {
    vi.useFakeTimers();
    try {
      let push!: ReadableStreamDefaultController<Uint8Array>;
      const upload = new ReadableStream<Uint8Array>({ start(controller) { push = controller; } });
      let signal: AbortSignal | undefined;
      const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
        signal = init?.signal ?? undefined;
        await new Response(init?.body).arrayBuffer();
        return new Response("{}", { status: 201 });
      });
      const request = new Request("https://ge.test/api/ge/bundles", {
        method: "POST", headers: { authorization: "Bearer ge-sk-0123456789ab.secret" },
        body: upload, duplex: "half",
      } as RequestInit & { duplex: "half" });
      const pending = forwardApiKeyRequest(request, ["bundles"], configuration, "ge-sk-0123456789ab.secret", fetcher);
      // A slow but live uplink: a chunk every 30 s for five minutes.
      for (let second = 0; second < 300; second += 30) {
        push.enqueue(new Uint8Array(8));
        await vi.advanceTimersByTimeAsync(30_000);
      }
      expect(signal?.aborted).toBe(false);
      push.close();
      expect((await pending).status).toBe(201);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("direct State Pack upload controls", () => {
  const open = ["refinement", "eval-artifacts", "state-packs", "demo.v1", "uploads"];
  const target = [...open, "736b9321-fef3-47dd-ba25-9458fbc2c6be", "target"];
  const signed = "https://storage.googleapis.com/b/staged?X-Goog-Signature=fixture";

  afterEach(() => {
    resetEventStreamShutdownForTest();
    vi.restoreAllMocks();
  });

  it.each([forwardAuthenticatedRequest, forwardDevHeaderRequest, forwardApiKeyRequest])(
    "counts raw JSON under each credential and reserves no payload route",
    async (forward) => {
      const limit = 1024 ** 2;
      const raw = '{"id":"demo.v1","id":"duplicate"}'.padEnd(limit);
      const query = "?request_id=bba9f96b-e6d5-4a14-a964-79146021af22";
      const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
        const body = await new Response(init?.body).text();
        return Response.json({ same: body === raw });
      });
      /** Build an open request with the same raw body handling as a client upload. */
      function send(body: string, size?: number) {
        return forward(new Request(`https://ge.test/api/ge/${open.join("/")}${query}`, {
          method: "POST",
          headers: {
            origin: configuration.origin,
            "content-type": "application/json",
            ...(size === undefined ? {} : { "content-length": String(size) }),
          },
          body,
        }), open, configuration, "test-credential", fetcher);
      }
      expect(await (await send(raw)).json()).toEqual({ same: true });
      expect(String(fetcher.mock.calls[0][0])).toBe(`${configuration.upstream}/${open.join("/")}${query}`);
      expect((await send(raw, limit + 1)).status).toBe(413);
      expect((await send(raw + " ")).status).toBe(413);
      expect(isUploadRoute(open)).toBe(false);
      expect(isUploadRoute(target)).toBe(false);
      expect(isUploadRoute([...target.slice(0, -1), "files", "0"])).toBe(false);
    },
  );

  it("returns the signed target only in an uncacheable JSON response", async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(
      Response.json({ method: "PUT", url: signed }, { headers: { "Cache-Control": "public" } }),
    );
    const reply = await forwardAuthenticatedRequest(new Request(`https://ge.test/api/ge/${target.join("/")}`, {
      method: "POST",
      headers: { origin: configuration.origin, "content-type": "application/json" },
      body: JSON.stringify({ sha256: "a".repeat(64) }),
    }), target, configuration, "session-token", fetcher);
    expect(reply.status).toBe(200);
    expect(reply.headers.get("cache-control")).toBe("no-store");
    expect(await reply.json()).toEqual({ method: "PUT", url: signed });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(new URL(String(fetcher.mock.calls[0][0])).origin).toBe(configuration.upstream);
  });

  it("cancels a stalled signed target body on shutdown and returns a redacted error", async () => {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const stalled = Promise.withResolvers<void>();
    const cancel = vi.fn();
    let upstream!: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({
      /** Deliver partial target JSON, then leave the next read pending. */
      start(controller) {
        upstream = controller;
        controller.enqueue(new TextEncoder().encode(`{"url":"${signed}"`));
      },
      /** Signal that the bridge is waiting for the rest of the response. */
      pull() { stalled.resolve(); },
      cancel,
    }, { highWaterMark: 0 });
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
      await new Response(init?.body).arrayBuffer();
      return new Response(body, { headers: { "content-type": "application/json" } });
    });
    const request = new Request(`https://ge.test/api/ge/${target.join("/")}`, {
      method: "POST",
      headers: { origin: configuration.origin, "content-type": "application/json" },
      body: JSON.stringify({ sha256: "a".repeat(64) }),
    });
    const pending = forwardAuthenticatedRequest(request, target, configuration, "session-token", fetcher);
    try {
      await stalled.promise;
      closeEventStreamsForShutdown();
      expect(cancel).toHaveBeenCalledOnce();
      const response = await pending;
      expect(response.status).toBe(502);
      expect(response.headers.get("cache-control")).toBe("no-store");
      expect(await response.text()).not.toContain("X-Goog-Signature");
      expect(log.mock.calls).toEqual([["GE API bridge could not complete a State Pack upload control request"]]);
    } finally {
      upstream.error(new Error("End the test's simulated upstream response"));
      await pending;
    }
  }, 1000);

  it.each(["network", "target response"])("hides signed details on %s failure", async (stage) => {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => {
      const failure = new Error(signed);
      if (stage === "network") throw failure;
      return new Response(new ReadableStream({
        start(controller) { controller.error(failure); },
      }));
    });
    const request = new Request(`https://ge.test/api/ge/${target.join("/")}`, {
      method: "POST",
      headers: { origin: configuration.origin },
    });
    const local = { ...configuration, upstream: "http://localhost:8001/?X-Goog-Signature=fixture" };
    const reply = await forwardAuthenticatedRequest(request, target, local, "session-token", fetcher);
    expect(reply.status).toBe(502);
    expect(reply.headers.get("cache-control")).toBe("no-store");
    expect(await reply.text()).not.toContain("X-Goog-Signature");
    expect(log.mock.calls).toEqual([["GE API bridge could not complete a State Pack upload control request"]]);
  });
});

it("forwards API timings and measures the upstream wait without caching the response", async () => {
  // Controlled clocks distinguish forwarded API durations from the bridge's wait.
  const clock = vi.spyOn(performance, "now").mockReturnValueOnce(100).mockReturnValueOnce(225);
  try {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response("ok", {
      headers: { "server-timing": "api;dur=80, db;dur=60" },
    }));
    const response = await forwardAuthenticatedRequest(
      new Request("https://ge.test/api/ge/tasks"), ["tasks"], configuration, "token", fetcher,
    );
    expect(response.headers.get("server-timing")).toBe("api;dur=80, db;dur=60, upstream;dur=125.00");
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(await response.text()).toBe("ok");
  } finally {
    clock.mockRestore();
  }
});

const harnessArchiveLocation = `https://github.com/openai/codex/archive/${"a".repeat(40)}.tar.gz`;

describe("harness archive redirects", /** Exercise redirect policy across all identity transports. */ () => {
  it.each([
    ["session GET", forwardAuthenticatedRequest, "GET"],
    ["API key GET", forwardApiKeyRequest, "GET"],
    ["development GET", forwardDevHeaderRequest, "GET"],
    ["session HEAD", forwardAuthenticatedRequest, "HEAD"],
    ["API key HEAD", forwardApiKeyRequest, "HEAD"],
    ["development HEAD", forwardDevHeaderRequest, "HEAD"],
  ] as const)("passes a pinned GitHub archive redirect to the %s caller without forwarding credentials", /** Verify canonical redirects drop credentials and are never followed. */ async (_name, forward, method) => {
    const cancel = vi.fn();
    const upstream = new Response(new ReadableStream({ cancel }), {
      status: 303,
      headers: { location: harnessArchiveLocation, "set-cookie": "secret=upstream", authorization: "Bearer secret" },
    });
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(upstream);
    const response = await forward(new Request("https://ge.test/api/ge/harnesses/codex/archive", { method }), ["harnesses", "codex", "archive"], configuration, "secret", fetcher);
    expect(response.status).toBe(303);
    expect(response.headers.get("location")).toBe(harnessArchiveLocation);
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(response.headers.get("set-cookie")).toBeNull();
    expect(response.headers.get("authorization")).toBeNull();
    expect(await response.text()).toBe("");
    expect(cancel).toHaveBeenCalledOnce();
    expect(fetcher).toHaveBeenCalledOnce();
    expect(String(fetcher.mock.calls[0][0])).toBe("https://api.internal.test/harnesses/codex/archive");
    expect(fetcher.mock.calls[0][1]?.redirect).toBe("manual");
  });

  it.each([
    ["https://attacker.test/archive.tar.gz", ["harnesses", "codex", "archive"], "GET", 303],
    [harnessArchiveLocation.replace("github.com", "github.com.attacker.test"), ["harnesses", "codex", "archive"], "GET", 303],
    [harnessArchiveLocation.replace("github.com", "user@github.com"), ["harnesses", "codex", "archive"], "GET", 303],
    [harnessArchiveLocation.replace("https:", "http:"), ["harnesses", "codex", "archive"], "GET", 303],
    [harnessArchiveLocation.replace("a".repeat(40), "main"), ["harnesses", "codex", "archive"], "GET", 303],
    [`${harnessArchiveLocation}?token=secret`, ["harnesses", "codex", "archive"], "GET", 303],
    [harnessArchiveLocation, ["tasks"], "GET", 303],
    [harnessArchiveLocation, ["harnesses", "versions", "v1", "archive"], "GET", 303],
    [harnessArchiveLocation, ["harnesses", "codex", "archive"], "POST", 303],
    [harnessArchiveLocation, ["harnesses", "codex", "archive"], "GET", 302],
  ])("refuses noncanonical archive redirects: %s %s %s %s", /** Verify unsupported routes and destinations remain refused. */ async (location, path, method, status) => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status, headers: { location } }));
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/", { method, headers: { origin: configuration.origin } }), path, configuration, "token", fetcher);
    expect(response.status).toBe(502);
    expect(response.headers.get("location")).toBeNull();
    expect(fetcher).toHaveBeenCalledOnce();
  });
});

describe("plugin sign-in redirects", /** Exercise the consent-page row of the redirect table. */ () => {
  const consent = "https://accounts.google.com/o/oauth2/v2/auth?client_id=c&state=s";

  it("passes Google's consent page to the signed-in admin without forwarding credentials", /** Verify the sign-in link reaches Google. */ async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status: 303, headers: { location: consent, "set-cookie": "secret=upstream" } }));
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/plugin-events/alert-triage/sign-in", { headers: { origin: configuration.origin } }), ["plugin-events", "alert-triage", "sign-in"], configuration, "token", fetcher);
    expect(response.status).toBe(303);
    expect(response.headers.get("location")).toBe(consent);
    expect(response.headers.get("set-cookie")).toBeNull();
  });

  it.each([
    ["github", "https://github.com/login/oauth/authorize?client_id=c&scope=repo&state=s"],
    ["gmail", consent],
  ] as const)("passes a named sign-in's consent page (%s), the path the card's buttons use", /** Verify `/sign-in/<name>` reaches its provider. */ async (name, location) => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status: 303, headers: { location } }));
    const path = ["plugin-events", "alert-triage", "sign-in", name];
    const response = await forwardAuthenticatedRequest(new Request(`https://ge.test/api/ge/${path.join("/")}`, { headers: { origin: configuration.origin } }), path, configuration, "token", fetcher);
    expect(response.status).toBe(303);
    expect(response.headers.get("location")).toBe(location);
  });

  it.each([
    ["https://accounts.google.com.attacker.test/o/oauth2/v2/auth?x=1", ["plugin-events", "alert-triage", "sign-in"]],
    ["https://github.com.attacker.test/login/oauth/authorize?x=1", ["plugin-events", "alert-triage", "sign-in", "github"]],
    ["https://github.com/login/oauth/authorize?x=1", ["plugin-events", "alert-triage", "sign-in", "github", "callback"]],
    ["https://github.com/login/oauth/authorize?x=1", ["plugin-events", "alert-triage", "sources", "github"]],
    ["https://attacker.test/?u=https://accounts.google.com/o/oauth2/v2/auth", ["plugin-events", "alert-triage", "sign-in"]],
    [consent, ["plugin-events", "alert-triage", "sign-in", "callback"]],
    [consent, ["tasks", "alert-triage", "sign-in"]],
  ] as const)("refuses any other destination or route: %s %s", /** Verify the row stays narrow. */ async (location, path) => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status: 303, headers: { location } }));
    const response = await forwardAuthenticatedRequest(new Request("https://ge.test/api/ge/", { headers: { origin: configuration.origin } }), [...path], configuration, "token", fetcher);
    expect(response.status).toBe(502);
  });
});

it("bounds docs image uploads on every bridge while permitting the full request envelope", /** Check each identity lane and request-size boundary. */ async () => {
  const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Consume the forwarded upload. */ async (_url, init) => {
    await new Response(init?.body).arrayBuffer();
    return new Response("{}", { status: 200 });
  });
  const path = ["docs", "images"];
  /** Build an upload with or without a declared length. */
  const make = (bytes: number, length: boolean) => new Request("https://ge.test/api/ge/docs/images", {
    method: "POST", headers: { origin: configuration.origin, ...(length ? { "content-length": String(bytes) } : {}) },
    body: new Uint8Array(bytes),
  });
  const send = [
    /** Forward with a presented API key. */
    (bytes: number, length: boolean) => forwardApiKeyRequest(make(bytes, length), path, configuration, "ge-sk-0123456789ab.secret", fetcher),
    /** Forward with the browser session token. */
    (bytes: number, length: boolean) => forwardAuthenticatedRequest(make(bytes, length), path, configuration, "token", fetcher),
    /** Forward with a local development identity. */
    (bytes: number, length: boolean) => forwardDevHeaderRequest(make(bytes, length), path, configuration, "dev-user", fetcher),
  ];
  const limit = 8 * 1024 * 1024 + 64 * 1024;
  for (const lane of send) {
    expect((await lane(2 * 1024 * 1024, true)).status).toBe(200);
    expect((await lane(limit, false)).status).toBe(200);
    expect((await lane(limit + 1, false)).status).toBe(413);
    expect((await lane(limit + 1, true)).status).toBe(413);
  }
});

it("passes a docs video upload of any declared size on every bridge", /** Check that no bridge caps a video below the API's own size count. */ async () => {
  const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Consume the forwarded upload. */ async (_url, init) => {
    await new Response(init?.body).arrayBuffer();
    return new Response("{}", { status: 201 });
  });
  const path = ["docs", "videos"];
  // Only the declared length is checked up front, so no body of that size is built here.
  /** Build a video upload that declares *bytes* bytes. */
  const make = (bytes: number) => new Request(`https://ge.test/api/ge/docs/videos?size=${bytes}`, {
    method: "POST", headers: { origin: configuration.origin, "content-length": String(bytes) }, body: "x",
  });
  const lanes = [
    /** Forward with a presented API key. */
    (bytes: number) => forwardApiKeyRequest(make(bytes), path, configuration, "ge-sk-0123456789ab.secret", fetcher),
    /** Forward with the browser session token. */
    (bytes: number) => forwardAuthenticatedRequest(make(bytes), path, configuration, "token", fetcher),
    /** Forward with a local development identity. */
    (bytes: number) => forwardDevHeaderRequest(make(bytes), path, configuration, "dev-user", fetcher),
  ];
  for (const lane of lanes) expect((await lane(4 * 1024 ** 3)).status).toBe(201);
});

it("passes a harness or MCP server archive of any declared size on every bridge", /** Check that no bridge refuses a source archive by its size. */ async () => {
  const fetcher = vi.fn<typeof fetch>().mockImplementation(/** Consume the forwarded upload. */ async (_url, init) => {
    await new Response(init?.body).arrayBuffer();
    return new Response("{}", { status: 201 });
  });
  for (const path of [["harnesses", "versions"], ["mcp-catalog", "servers"]]) {
    // Only the declared length is checked up front, so no body of that size is built here.
    /** Build an upload that declares *bytes* bytes. */
    const make = (bytes: number) => new Request(`https://ge.test/api/ge/${path.join("/")}`, {
      method: "POST", headers: { origin: configuration.origin, "content-length": String(bytes) }, body: "x",
    });
    const lanes = [
      /** Forward with a presented API key. */
      (bytes: number) => forwardApiKeyRequest(make(bytes), path, configuration, "ge-sk-0123456789ab.secret", fetcher),
      /** Forward with the browser session token. */
      (bytes: number) => forwardAuthenticatedRequest(make(bytes), path, configuration, "token", fetcher),
      /** Forward with a local development identity. */
      (bytes: number) => forwardDevHeaderRequest(make(bytes), path, configuration, "dev-user", fetcher),
    ];
    for (const lane of lanes) expect((await lane(4 * 1024 ** 3)).status).toBe(201);
  }
});

it("forwards sandbox setup uploads of any declared size on every bridge and keeps sibling routes capped", async () => {
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
    await new Response(init?.body).arrayBuffer();
    return new Response("{}", { status: 201 });
  });
  const make = (path: string[], bytes: number, length = true) => new Request(`https://ge.test/api/ge/${path.join("/")}`, {
    method: "POST",
    headers: { origin: configuration.origin, authorization: "Bearer ge-sk-0123456789ab.secret", ...(length ? { "content-length": String(bytes) } : {}) },
    body: length ? "x" : new Uint8Array(bytes),
  });
  for (const path of [["sandbox-setups"], ["sandbox-setups", "s1", "revisions"], ["sandboxes", "s1", "carry-in"]]) {
    expect((await forwardApiKeyRequest(make(path, 4 * 1024 ** 3), path, configuration, "ge-sk-0123456789ab.secret", fetcher)).status).toBe(201);
    expect((await forwardApiKeyRequest(make(path, 2 * 1024 * 1024, false), path, configuration, "ge-sk-0123456789ab.secret", fetcher)).status).toBe(201);
    expect((await forwardAuthenticatedRequest(make(path, 4 * 1024 ** 3), path, configuration, "token", fetcher)).status).toBe(201);
    expect((await forwardDevHeaderRequest(make(path, 4 * 1024 ** 3), path, configuration, "dev-user", fetcher)).status).toBe(201);
  }
  for (const sibling of [["sandbox-setups", "s1"], ["sandbox-setups", "s1", "revisions", "1"], ["sandboxes"], ["sandboxes", "s1"], ["sandboxes", "s1", "carry-in", "extra"], ["sandboxes", "s1", "delete"]]) {
    expect((await forwardApiKeyRequest(make(sibling, 2 * 1024 * 1024), sibling, configuration, "ge-sk-0123456789ab.secret", fetcher)).status).toBe(413);
    expect((await forwardAuthenticatedRequest(make(sibling, 258 * 1024 * 1024), sibling, configuration, "token", fetcher)).status).toBe(413);
    expect((await forwardDevHeaderRequest(make(sibling, 258 * 1024 * 1024), sibling, configuration, "dev-user", fetcher)).status).toBe(413);
  }
});
