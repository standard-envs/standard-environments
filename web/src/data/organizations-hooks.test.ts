import { expect, it } from "vitest";

import { billingFromZero } from "./organizations-hooks";

const T0 = 1_700_000_000_000;
const ME = "me";

/** A replica member row in *organizationId*. */
function member(organizationId: string, userId: string, role: string) {
  return { organizationId, userId, role, createdAt: T0 };
}

it("takes the viewer's role from their own member row, never another member's", /** The replica's `usable` rows can carry several members. */ () => {
  const rows = [
    { organizationId: "acme", name: "Acme", kind: "shared", createdAt: T0, members: [member("acme", "bob", "owner"), member("acme", ME, "member")] },
    { organizationId: "std", name: "Standard Environments", kind: "internal", createdAt: T0, members: [] },
  ];

  const { organizations } = billingFromZero(rows, ME);

  expect(organizations.map(/** Each organization's role. */ (org) => [org.organizationId, org.role])).toEqual([["acme", "member"], ["std", null]]);
});
