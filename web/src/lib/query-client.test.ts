import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import { ApiRequestError } from "@/data/client";
import { DatasetRequestError } from "@/data/dataset-client";

import { queryView } from "./page-reads";
import { createQueryClient } from "./query-client";

/** Cache rows under *queryKey*, then re-read it with a read that fails with *error*. */
async function rereadFailing(client: QueryClient, queryKey: QueryKey, error: Error) {
  client.setQueryData(queryKey, ["row"]);
  await expect(client.fetchQuery({ queryKey, queryFn: () => Promise.reject(error), retry: false, staleTime: 0 }))
    .rejects.toBe(error);
  return client.getQueryState(queryKey)!;
}

describe("createQueryClient", () => {
  it.each([
    ["ApiRequestError", new ApiRequestError("forbidden", 403)],
    ["DatasetRequestError", new DatasetRequestError("forbidden", 403)],
  ])("drops a query's cached rows when the server refuses its re-read with 403 (%s)", async (_, error) => {
    const state = await rereadFailing(createQueryClient(), ["runs", "a"], error);
    expect(state).toMatchObject({ status: "error", data: undefined, dataUpdatedAt: 0 });
    expect(queryView(state, { keepsData: true }), "RED-WITNESS a refused re-read leaves no rows on screen").toBe("failed");
  });

  it.each([
    ["a 401", new ApiRequestError("expired", 401)],
    ["a 502", new ApiRequestError("down", 502)],
    ["a network failure", new TypeError("Failed to fetch")],
  ])("keeps a query's cached rows when its re-read fails with %s", async (_, error) => {
    const state = await rereadFailing(createQueryClient(), ["runs", "a"], error);
    expect(state).toMatchObject({ status: "error", data: ["row"] });
    expect(queryView(state, { keepsData: true })).toBe("content");
  });

  it("shows the failure view for a 403 on a first read, with no rows yet, and rejects with that 403", async () => {
    const client = createQueryClient();
    const error = new ApiRequestError("forbidden", 403);
    await expect(client.fetchQuery({ queryKey: ["runs", "b"], queryFn: () => Promise.reject(error), retry: false }))
      .rejects.toBe(error);
    const state = client.getQueryState(["runs", "b"])!;
    expect(state).toMatchObject({ status: "error", data: undefined });
    expect(queryView(state, { keepsData: true })).toBe("failed");
  });
});
