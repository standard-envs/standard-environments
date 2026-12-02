import { expect, it } from "vitest";

import { useZeroPeopleAccounts, useZeroPeopleInvitations, useZeroPeopleState } from "./zero-reads";

it("keeps one pick function for each People view", () => {
  expect(useZeroPeopleAccounts.toString()).not.toMatch(/=> row/);
  expect(useZeroPeopleInvitations.toString()).not.toMatch(/=> row/);
  expect(useZeroPeopleState.toString()).not.toMatch(/=> row/);
});
