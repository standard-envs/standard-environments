import { afterEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "./test-support";
import {
  ComputeUsageRequestError,
  closeUsageMonth,
  fetchUsageAttempts,
  formatMicros,
  partLabel,
} from "./compute-usage-client";

/** A minimal fetch Response carrying *payload* as JSON with *status*. */
function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
}

afterEach(() => vi.unstubAllGlobals());

describe("part labels", () => {
  it("names the public address instead of calling it Other", () => {
    expect(partLabel("address")).toBe("Public address");
    expect(partLabel("gpu:Nvidia L4 GPU")).toBe("GPU · Nvidia L4");
    expect(partLabel("something-new")).toBe("Other");
  });
});

describe("compute usage client", () => {
  it("asks for one feature's page in the sort it names", async () => {
    const fetchMock = vi.fn(async () =>
      response({ attempts: [], page: 2, page_size: 50, total: 51, sort: "billed" }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const page = await fetchUsageAttempts({
      month: "2026-09",
      userId: "user/amy",
      feature: "run-analysis",
      sort: "billed",
      page: 2,
    });

    expect(fetchMock).toHaveBeenCalledWith(
      apiUrl("/admin/compute-usage/months/2026-09/users/user%2Famy/attempts?sort=billed&page=2&feature=run-analysis"),
      expect.anything(),
    );
    expect(page).toMatchObject({ page: 2, pageSize: 50, total: 51 });
  });

  it("carries the API's refusal of a second close", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response({ detail: "2026-09 is already closed" }, 409)));

    await expect(closeUsageMonth("2026-09")).rejects.toEqual(
      new ComputeUsageRequestError("2026-09 is already closed", 409),
    );
  });

  it("shows a part of a cent exactly and anything larger to the cent", () => {
    expect(formatMicros(-1)).toBe("-$0.000001");
    expect(formatMicros(344_366_000)).toBe("$344.37");
    expect(formatMicros(0)).toBe("$0.00");
  });
});
