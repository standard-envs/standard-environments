import { afterEach, describe, expect, it, vi } from "vitest";

import { fetchPersonNames } from "./person-names-client";
import { apiUrl } from "./test-support";

// `PersonNameRead` rows as routers/identity.py returns them.
const ROWS = [
  { user_id: "dev-admin", name: "Ada Lovelace", role: "admin" },
  { user_id: "7b1c2f6e-0000-4000-8000-000000000001", name: null, role: "contributor" },
];

function answer(rows: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => rows } as Response;
}

afterEach(() => vi.unstubAllGlobals());

describe("fetchPersonNames", () => {
  it("asks for every id in one request and leaves out ids that are no account", async () => {
    const fetchMock = vi.fn().mockResolvedValue(answer(ROWS));
    vi.stubGlobal("fetch", fetchMock);

    const names = await fetchPersonNames([ROWS[0].user_id, ROWS[1].user_id, "gone"]);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const url = new URL(fetchMock.mock.calls[0][0] as string, "http://x");
    expect(url.pathname).toBe(new URL(apiUrl("/identity/names"), "http://x").pathname);
    expect(url.searchParams.getAll("user_id")).toEqual([ROWS[0].user_id, ROWS[1].user_id, "gone"]);
    expect(names.get("dev-admin")).toEqual({ name: "Ada Lovelace", role: "admin" });
    expect(names.get(ROWS[1].user_id)).toEqual({ name: null, role: "contributor" });
    expect(names.has("gone")).toBe(false);
  });

  it("splits more than 100 ids across requests", async () => {
    const fetchMock = vi.fn().mockResolvedValue(answer([]));
    vi.stubGlobal("fetch", fetchMock);

    await fetchPersonNames(Array.from({ length: 101 }, (_, index) => `account-${index}`));

    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("fails when the API refuses", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(answer({ detail: "no" }, 401)));

    await expect(fetchPersonNames(["dev-admin"])).rejects.toThrow("HTTP 401");
  });
});
