import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiRequestError } from "./client";
import { fetchActivity } from "./activity-client";

afterEach(() => vi.unstubAllGlobals());

describe("fetchActivity", () => {
  it("throws a refusal with its status, so the live reader does not ask again", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ detail: "owner only" }, { status: 403 })));

    const failure = await fetchActivity("2026-11-01T00:00:00.000Z").catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiRequestError);
    expect(failure).toMatchObject({ status: 403, message: "owner only" });
  });
});
