import { expect, it } from "vitest";

import { billingFromZero, membersFromZero } from "./organizations-hooks";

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
    { invitationId: "i1", organizationId: "acme", email: "me@example.test", role: "owner", createdAt: T0, organization: org },
    { invitationId: "i2", organizationId: "late", email: "me@example.test", role: "member", createdAt: T0, organization: null },
  ];

  const { invitations } = billingFromZero([], received, ME);

  expect(invitations).toEqual([{ invitationId: "i1", organizationId: "acme", organizationName: "Acme", role: "owner" }]);
});

it("lists members by name only and keeps each invitation's email", /** The replica has no member emails; invitations carry theirs. */ () => {
  const detail = {
    organizationId: "acme", name: "Acme", kind: "shared", createdAt: T0,
    members: [{ ...member("acme", ME, "owner"), user: { displayName: "Me" } }, { ...member("acme", "ghost", "member"), user: null }],
    invitations: [{ invitationId: "i1", organizationId: "acme", email: "carol@example.test", role: "member", createdAt: T0 }],
  };

  const mapped = membersFromZero(detail);

  expect(mapped.members).toEqual([{ userId: ME, displayName: "Me", role: "owner" }, { userId: "ghost", displayName: null, role: "member" }]);
  expect(mapped.invitations).toEqual([{ invitationId: "i1", email: "carol@example.test", role: "member" }]);
});
