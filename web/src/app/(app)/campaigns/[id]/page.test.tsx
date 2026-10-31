import { describe, expect, it, vi } from "vitest";

import CampaignPage from "./page";

vi.mock("./campaign-board", () => ({ CampaignBoard: () => null }));

/** The fields the page hands the board for one URL's query. */
async function boardProps(duplicate?: string | string[]) {
  const page = await CampaignPage({
    params: Promise.resolve({ id: "c1" }),
    searchParams: Promise.resolve({ duplicate }),
  });
  return page.props;
}

describe("the campaign page", () => {
  it("reads a duplicate start's differences from the query", async () => {
    expect((await boardProps("lane,judge")).duplicateOf).toEqual(["lane", "judge"]);
  });

  it("reads a repeated duplicate parameter instead of crashing", async () => {
    expect((await boardProps(["lane", "judge"])).duplicateOf).toEqual(["lane", "judge"]);
  });

  it("passes no differences for an ordinary visit", async () => {
    expect((await boardProps()).duplicateOf).toBeNull();
  });
});
