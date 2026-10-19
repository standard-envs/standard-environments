// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";

import { GET } from "./route";

afterEach(() => vi.unstubAllGlobals());

/** Stub `fetch` to answer with `response`, or reject when it is an Error. */
function apiAnswers(response: Response | Error) {
  const fetch = vi.fn(async () => {
    if (response instanceof Error) throw response;
    return response;
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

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

it("shares one API call between concurrent probes", async () => {
  let answer!: (response: Response) => void;
  const fetch = vi.fn(() => new Promise<Response>((resolve) => { answer = resolve; }));
  vi.stubGlobal("fetch", fetch);

  const probes = Promise.all([GET(), GET(), GET()]);
  await Promise.resolve();
  answer(Response.json({ status: "ok" }));
  const responses = await probes;

  expect(fetch).toHaveBeenCalledTimes(1);
  expect(responses.map((response) => response.status)).toEqual([200, 200, 200]);
});

it("asks the API again once the shared call has finished", async () => {
  const fetch = apiAnswers(Response.json({ status: "ok" }));
  fetch.mockImplementation(async () => Response.json({ status: "ok" }));

  await GET();
  await GET();

  expect(fetch).toHaveBeenCalledTimes(2);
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
    expect(fetch).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(8_000);
  } finally {
    vi.useRealTimers();
  }
});
