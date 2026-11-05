import { afterEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "./test-support";

import { sendPageView } from "./page-views-client";

afterEach(() => vi.unstubAllGlobals());

describe("sendPageView", () => {
  it("posts the path to the usage route through the bridge and outlives the page", () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    sendPageView("/runs/0b8e");

    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe(apiUrl("/usage/page-views"));
    expect(init).toMatchObject({ method: "POST", keepalive: true });
    expect(JSON.parse(init.body)).toEqual({ path: "/runs/0b8e" });
  });

  it("drops a failed send instead of raising it", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
    expect(() => sendPageView("/tasks")).not.toThrow();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
});
