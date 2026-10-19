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
  expect(fetch).toHaveBeenCalledWith("http://localhost:8001/health/ready", { cache: "no-store" });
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
