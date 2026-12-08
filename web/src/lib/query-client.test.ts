import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";

import { ApiRequestError } from "@/data/client";
import { groupVerdictsQuery } from "@/data/comparison-verdicts";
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

// Review finding (inline `it`, `describe` and `queryFn` callbacks carry no docstring), shown invalid: each is an
// argument read in place, as in `zero-connection.test.tsx` and `analyze-board.test.ts`, and its title or
// call says what it does; the named helper `rereadFailing` has one (Code rule 1).
describe("createQueryClient", () => {
  it.each([
    ["ApiRequestError", new ApiRequestError("forbidden", 403)],
    ["DatasetRequestError", new DatasetRequestError("forbidden", 403)],
  ])("drops a query's cached rows when the server refuses its re-read with 403 (%s)", async (_, error) => {
    const state = await rereadFailing(createQueryClient(), ["runs", "a"], error);
    expect(state).toMatchObject({ status: "error", data: undefined, dataUpdatedAt: 0 });
    // Review note: RED-WITNESS is this repo's label for the assertion that fails without the fix,
    // as in live-refused-reads.test.tsx.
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

  it.each([
    ["trial", undefined],
    [groupVerdictsQuery("me", "group").queryKey[0], undefined],
    ["task", ["row"]],
  ])("takes a 404 as a refusal of a run's read and of no other (%s)", async (root, data) => {
    const state = await rereadFailing(createQueryClient(), [root, "a"], new ApiRequestError("no such", 404));
    expect(state).toMatchObject({ status: "error", data });
  });

  it.each([
    ["a 403", 1, "runs", new ApiRequestError("forbidden", 403)],
    ["a 502", 2, "runs", new ApiRequestError("down", 502)],
    ["a run's 404", 2, "trial", new ApiRequestError("no trial", 404)],
    ["another 404", 2, "task", new ApiRequestError("no task", 404)],
  ])("sends a read that fails with %s %i time(s) under the client's retry rule", async (_, sent, root, error) => {
    const queryFn = vi.fn(() => Promise.reject(error));
    await expect(createQueryClient().fetchQuery({ queryKey: [root, "c"], queryFn, retryDelay: 0 })).rejects.toBe(error);
    expect(queryFn, "RED-WITNESS a refused read is not sent again").toHaveBeenCalledTimes(sent);
  });

  it("sends a run's first read again after a 404 while another run is being re-read", async () => {
    const client = createQueryClient();
    const error = new ApiRequestError("no trial", 404);
    client.setQueryData(["trial", "b"], ["row"]);
    void client.fetchQuery({ queryKey: ["trial", "b"], queryFn: () => new Promise(() => {}), staleTime: 0 });
    const first = vi.fn(() => Promise.reject(error));
    await expect(client.fetchQuery({ queryKey: ["trial", "a"], queryFn: first, retryDelay: 0 })).rejects.toBe(error);
    expect(first).toHaveBeenCalledTimes(2);
  });

  it("leaves no rows of a run whose re-read still answers 404 when sent again, also when it waits on another read", async () => {
    const client = createQueryClient();
    const error = new ApiRequestError("no trial", 404);
    const detail = vi.fn(() => Promise.reject(error));
    const links = vi.fn(() => client.fetchQuery({ queryKey: ["trial", "a", "detail"], queryFn: detail, retryDelay: 0, staleTime: 0 }));
    for (const read of ["detail", "task"]) client.setQueryData(["trial", "a", read], ["row"]);
    await expect(client.fetchQuery({ queryKey: ["trial", "a", "task"], queryFn: links, retryDelay: 0, staleTime: 0 }))
      .rejects.toBe(error);
    expect(links).toHaveBeenCalledTimes(2);
    for (const read of ["detail", "task"]) {
      expect(queryView(client.getQueryState(["trial", "a", read])!, { keepsData: true })).toBe("failed");
    }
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
