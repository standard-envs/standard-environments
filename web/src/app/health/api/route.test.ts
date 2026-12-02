// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";

import { GET } from "./route";

afterEach(() => vi.unstubAllGlobals());

it("accepts healthy probes that each finish within the shared deadline", /** Run both dependencies without adding their durations. */ async () => {
  vi.useFakeTimers();
  try {
    vi.stubGlobal("fetch", vi.fn(/** Answer each dependency after its own delay. */ (url: string, init: RequestInit) =>
      new Promise<Response>(/** Complete or abort the pending response. */ (resolve, reject) => {
        const timer = setTimeout(/** Deliver a healthy response. */ () => resolve(Response.json({ status: "ok" })), url.endsWith("/health/ready") ? 6_000 : 3_000);
        init.signal?.addEventListener("abort", /** Abort without leaving a timer. */ () => {
          clearTimeout(timer);
          reject(new DOMException("aborted", "AbortError"));
        }, { once: true });
      }),
    ));
    const pending = GET();
    await vi.advanceTimersByTimeAsync(8_000);
    expect((await pending).status).toBe(200);
  } finally {
    vi.useRealTimers();
  }
});

/** Stub `fetch` to answer with `response`, or reject when it is an Error. */
function apiAnswers(response: Response | Error) {
  const fetch = vi.fn(async () => {
    if (response instanceof Error) throw response;
    return response.clone();
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

// Review finding shown invalid: Code rule 2 requires a docstring on this test callback.
it("answers 503 when Temporal is unavailable even if readiness is healthy", /** Keep a Temporal outage visible. */ async () => {
  const fetch = vi.fn(/** Answer independently for each dependency. */ async (url: string) => Response.json({ status: url.endsWith("/health/temporal") ? "degraded" : "ok" }));
  vi.stubGlobal("fetch", fetch);

  const response = await GET();
  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ status: "degraded" });
  expect(fetch).toHaveBeenCalledWith("http://localhost:8001/health/temporal", expect.objectContaining({ cache: "no-store" }));
});

it("answers 503 when readiness is degraded even if Temporal is healthy", /** Keep a readiness outage visible. */ async () => {
  const fetch = vi.fn(/** Answer independently for each dependency. */ async (url: string) => Response.json({ status: url.endsWith("/health/ready") ? "degraded" : "ok" }));
  vi.stubGlobal("fetch", fetch);

  const response = await GET();
  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ status: "degraded" });
  expect(fetch).toHaveBeenCalledWith("http://localhost:8001/health/ready", expect.objectContaining({ cache: "no-store" }));
});

it.each(["failure", "error"])("answers 503 when the Temporal request has a %s", /** Report a failed Temporal call. */ async (kind) => {
  vi.stubGlobal("fetch", vi.fn(/** Fail only the Temporal request. */ async (url: string) => {
    if (!url.endsWith("/health/temporal")) return Response.json({ status: "ok" });
    if (kind === "failure") throw new TypeError("connection failed");
    return new Response("unavailable", { status: 503 });
  }));
  const response = await GET();
  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ status: "degraded" });
});

it("names Temporal in the log when its request fails", /** Identify which dependency failed. */ async () => {
  const log = vi.spyOn(console, "error").mockImplementation(/** Suppress the expected failure log. */ () => {});
  try {
    vi.stubGlobal("fetch", vi.fn(/** Fail only the Temporal request. */ async (url: string) => {
      if (url.endsWith("/health/temporal")) throw new TypeError("connection failed");
      return Response.json({ status: "ok" });
    }));
    expect((await GET()).status).toBe(503);
    expect(log).toHaveBeenCalledWith("API not ready", "/health/temporal", expect.any(TypeError));
  } finally {
    log.mockRestore();
  }
});

it("gives up on a hung Temporal request within the existing deadline", /** Bound the complete probe. */ async () => {
  vi.useFakeTimers();
  try {
    vi.stubGlobal("fetch", vi.fn(/** Hold the Temporal request until it is aborted. */ (url: string, init: RequestInit) => {
      if (!url.endsWith("/health/temporal")) return Promise.resolve(Response.json({ status: "ok" }));
      return new Promise<Response>(/** Fail the request on abort. */ (_resolve, reject) => {
        init.signal?.addEventListener("abort", /** Propagate the timeout. */ () => reject(new DOMException("aborted", "AbortError")));
      });
    }));
    const pending = GET();
    await vi.advanceTimersByTimeAsync(8_000);
    const response = await pending;
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ status: "degraded" });
  } finally {
    vi.useRealTimers();
  }
});

it("answers ok when the API is ready", async () => {
  const fetch = apiAnswers(Response.json({ status: "ok", version: "1.2.3" }));

  const response = await GET();

  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({ status: "ok" });
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(fetch).toHaveBeenCalledWith("http://localhost:8001/health/ready", {
    cache: "no-store",
    signal: expect.any(AbortSignal),
  });
  expect(fetch).toHaveBeenCalledWith("http://localhost:8001/health/temporal", {
    cache: "no-store",
    signal: expect.any(AbortSignal),
  });
});

it("answers 503 without the API's detail when a dependency is down", async () => {
  apiAnswers(Response.json({ status: "degraded", database: "error: OperationalError", version: "1.2.3" }));

  const response = await GET();

  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ status: "degraded" });
});

it("answers 503 when the API does not answer", async () => {
  apiAnswers(new TypeError("fetch failed"));

  const response = await GET();

  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ status: "degraded" });
});

it("answers 503 when the API errors", async () => {
  apiAnswers(new Response("boom", { status: 500 }));

  const response = await GET();

  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ status: "degraded" });
});

it("shares one readiness and one Temporal call between concurrent probes", async () => {
  let answer!: (response: Response) => void;
  const fetch = vi.fn(/** Keep readiness pending and answer Temporal. */ (url: string) => url.endsWith("/health/temporal")
    ? Promise.resolve(Response.json({ status: "ok" }))
    : new Promise<Response>(/** Expose the readiness response. */ (resolve) => { answer = resolve; }));
  vi.stubGlobal("fetch", fetch);

  const probes = Promise.all([GET(), GET(), GET()]);
  await Promise.resolve();
  answer(Response.json({ status: "ok" }));
  const responses = await probes;

  expect(fetch).toHaveBeenCalledTimes(2);
  expect(responses.map((response) => response.status)).toEqual([200, 200, 200]);
});

it("asks the API again once the shared call has finished", async () => {
  const fetch = apiAnswers(Response.json({ status: "ok" }));
  fetch.mockImplementation(async () => Response.json({ status: "ok" }));

  await GET();
  await GET();

  expect(fetch).toHaveBeenCalledTimes(4);
});

it("gives up on a hung API before the uptime check does, then asks afresh", async () => {
  vi.useFakeTimers();
  try {
    const fetch = vi.fn(
      (_url: string, init: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        }),
    );
    vi.stubGlobal("fetch", fetch);

    const hung = GET();
    await vi.advanceTimersByTimeAsync(8_000);
    const response = await hung;

    expect(response.status).toBe(503);
    void GET();
    expect(fetch).toHaveBeenCalledTimes(4);
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      "http://localhost:8001/health/ready",
      "http://localhost:8001/health/temporal",
      "http://localhost:8001/health/ready",
      "http://localhost:8001/health/temporal",
    ]);
    await vi.advanceTimersByTimeAsync(8_000);
  } finally {
    vi.useRealTimers();
  }
});
