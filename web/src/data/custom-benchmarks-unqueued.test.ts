import { afterEach, expect, it, vi } from "vitest";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";

afterEach(() => { vi.unstubAllGlobals(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it("reads custom benchmarks directly with the caller's abort signal", async () => {
  const request = vi.fn<typeof fetch>(async () => Response.json({ items: [] }));
  const lock = vi.fn(() => { throw new Error("unexpected benchmark lock"); });
  vi.stubGlobal("fetch", request);
  Object.defineProperty(navigator, "locks", { configurable: true, value: { request: lock } });
  const controller = new AbortController();
  expect(await fetchCustomBenchmarkJson("/custom-benchmarks", { signal: controller.signal })).toEqual({ items: [] });
  expect(request).toHaveBeenCalledOnce();
  expect(request.mock.calls[0]?.[1]).toMatchObject({ method: "GET", signal: controller.signal });
  expect(lock).not.toHaveBeenCalled();
});
