import { expect, it } from "vitest";

import { useZeroPeopleAccounts, useZeroPeopleInvitations, useZeroPeopleState } from "./zero-reads";

it("keeps one pick function for each People view", /** Each hook passes its module-level pick, so a render does not reopen the view. */ () => {
  expect(useZeroPeopleAccounts.toString()).toContain("pickPersonAccount");
  expect(useZeroPeopleInvitations.toString()).toContain("pickPersonInvitation");
  expect(useZeroPeopleState.toString()).toContain("pickPeopleState");
  expect(useZeroPeopleAccounts.toString()).not.toMatch(/=> row/);
  expect(useZeroPeopleInvitations.toString()).not.toMatch(/=> row/);
  expect(useZeroPeopleState.toString()).not.toMatch(/=> row/);
});
