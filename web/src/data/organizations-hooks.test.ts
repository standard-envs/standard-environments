import { afterEach, expect, it, vi } from "vitest";

import { billingFromZero } from "./organizations-hooks";

vi.mock("@/lib/zero-reads", /** Keep the real module available for pure mapper tests. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
}));

afterEach(/** Reset mocks after each test. */ () => {
  vi.resetAllMocks();
});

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

  const { organizations } = billingFromZero(rows, [], ME);

  expect(organizations.map(/** Each organization's role. */ (org) => [org.organizationId, org.role])).toEqual([["acme", "member"], ["std", null]]);
});

it("drops a received invitation whose organization the replica has not delivered", /** The accept button needs the organization's name. */ () => {
  const org = { organizationId: "acme", name: "Acme", kind: "shared", createdAt: T0 };
  const received = [
    { invitationId: "i1", organizationId: "acme", email: "me@example.test", role: "owner", invitedBy: "cat", createdAt: T0, organization: org, inviter: { displayName: "Cat" } },
    { invitationId: "i2", organizationId: "late", email: "me@example.test", role: "member", invitedBy: "cat", createdAt: T0, organization: null },
  ];

  const { invitations } = billingFromZero([], received, ME);

  expect(invitations).toEqual([{ invitationId: "i1", organizationId: "acme", organizationName: "Acme", invitedByName: "Cat", role: "owner" }]);
});
