import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { clearPendingWrites, PENDING_WRITE_MS } from "@/lib/pending-writes";

import { acceptInvitation, createBillingOrganization, fetchBillingMembers, fetchBillingOrganizations, inviteToOrganization, setMemberRole } from "./organizations-client";
import { billingFromZero, membersFromZero, useBillingChanges, useBillingMembers, useBillingOrganizations } from "./organizations-hooks";

/** The replica answers each case holds. */
const replica = vi.hoisted(/** The replica answers each case holds. */ () => ({ detail: undefined as unknown, usable: undefined as unknown, received: undefined as unknown }));

vi.mock("@/lib/zero-reads", /** Mock the three organization reads beside the real module. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroUsableOrganizations: /** The organizations this case holds. */ () => replica.usable,
  useZeroReceivedInvitations: /** The invitations this case holds. */ () => replica.received,
  useZeroOrganizationDetail: /** The organization detail this case holds. */ () => replica.detail,
}));
vi.mock("./organizations-client", /** Replace the REST calls these cases drive. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("./organizations-client")>()),
  acceptInvitation: vi.fn(),
  createBillingOrganization: vi.fn(),
  fetchBillingMembers: vi.fn(),
  fetchBillingOrganizations: vi.fn(),
  inviteToOrganization: vi.fn(),
  setMemberRole: vi.fn(),
}));

afterEach(/** Drop writes and timers a case left. */ () => {
  clearPendingWrites();
  vi.useRealTimers();
  vi.resetAllMocks();
});

const T0 = 1_700_000_000_000;
const ME = "me";
const ACME = "acme";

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

it("lists members by name only and keeps each invitation's email", /** The replica has no member emails; invitations carry theirs. */ () => {
  const detail = {
    organizationId: "acme", name: "Acme", kind: "shared", createdAt: T0,
    members: [{ ...member("acme", ME, "owner"), user: { displayName: "Me" } }, { ...member("acme", "ghost", "member"), user: null }],
    invitations: [{ invitationId: "i1", organizationId: "acme", email: "carol@example.test", role: "member", invitedBy: "ann", createdAt: T0 }],
  };

  const mapped = membersFromZero(detail);

  expect(mapped.members).toEqual([{ userId: ME, displayName: "Me", role: "owner" }, { userId: "ghost", displayName: null, role: "member" }]);
  expect(mapped.invitations).toEqual([{ invitationId: "i1", email: "carol@example.test", role: "member" }]);
});

/** Acme's replica detail: the viewer as owner and Bob as a member, no invitations. */
const ACME_DETAIL = {
  organizationId: ACME, name: "Acme", kind: "shared", createdAt: T0,
  members: [{ ...member(ACME, ME, "owner"), user: { displayName: "Me" } }, { ...member(ACME, "bob", "member"), user: { displayName: "Bob" } }],
  invitations: [],
};
const CAROL = { invitationId: "inv-2", email: "carol@example.test", role: "member" as const };

/** One fresh query client's provider for a rendered hook. */
function provider() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  /** Wrap the hook in the client. */
  function Wrapper({ children }: { children: ReactNode }) { return createElement(QueryClientProvider, { client }, children); }
  return Wrapper;
}

/** Render Acme's members beside the changes, then invite Carol and let the write's one shot end. */
async function inviteCarolAndExpire() {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  replica.detail = ACME_DETAIL;
  vi.mocked(inviteToOrganization).mockResolvedValue(CAROL);
  const hook = renderHook(/** The members read and the changes. */ () => ({ read: useBillingMembers(ACME, true), changes: useBillingChanges(ME) }), { wrapper: provider() });
  await act(/** Invite Carol. */ async () => { await hook.result.current.changes.invite.mutateAsync({ organizationId: ACME, email: CAROL.email, role: "member" }); });
  expect(hook.result.current.read.data?.invitations).toEqual([CAROL]);
  act(/** End the write's one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  return hook;
}

it("keeps an invitation on screen while REST rereads after its write's one shot", /** The expired answer holds until REST answers. */ async () => {
  vi.mocked(fetchBillingMembers).mockReturnValue(new Promise(() => {}));

  const { result } = await inviteCarolAndExpire();

  await waitFor(() => expect(fetchBillingMembers).toHaveBeenCalled());
  expect(result.current.read.data?.invitations).toEqual([CAROL]);
});

it("keeps a created organization on screen while REST rereads after its write's one shot", /** The list holds the expired answer too. */ async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  replica.usable = [];
  replica.received = [];
  const created = { organizationId: "new", name: "Newco", kind: "shared" as const, role: "owner" as const };
  vi.mocked(createBillingOrganization).mockResolvedValue(created);
  vi.mocked(fetchBillingOrganizations).mockReturnValue(new Promise(() => {}));
  const { result } = renderHook(/** The list read and the changes. */ () => ({ read: useBillingOrganizations(ME, "me@example.test"), changes: useBillingChanges(ME) }), { wrapper: provider() });
  await act(/** Create Newco. */ async () => { await result.current.changes.create.mutateAsync("Newco"); });
  expect(result.current.read.data?.organizations).toEqual([created]);
  act(/** End the write's one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));

  await waitFor(() => expect(fetchBillingOrganizations).toHaveBeenCalled());

  expect(result.current.read.data?.organizations).toEqual([created]);
});

it("keeps an expired invitation through a replica change to another member", /** Only a change to its own row ends the REST fallback. */ async () => {
  vi.mocked(fetchBillingMembers).mockResolvedValue({ members: membersFromZero(ACME_DETAIL).members, invitations: [CAROL] });
  const hook = await inviteCarolAndExpire();
  await waitFor(() => expect(hook.result.current.read.isSuccess).toBe(true));

  replica.detail = { ...ACME_DETAIL, members: [ACME_DETAIL.members[0], { ...ACME_DETAIL.members[1], role: "owner" }] };
  hook.rerender();

  expect(hook.result.current.read.data?.invitations).toEqual([CAROL]);
});

/** Render Acme's members beside the changes, make Bob an owner and let that write's one shot end with REST answering. */
async function makeBobOwnerAndExpire() {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  replica.detail = ACME_DETAIL;
  vi.mocked(setMemberRole).mockResolvedValue(undefined);
  vi.mocked(fetchBillingMembers).mockResolvedValue({ members: [{ userId: "bob", displayName: "Bob", role: "owner" }], invitations: [] });
  const hook = renderHook(/** The members read and the changes. */ () => ({ read: useBillingMembers(ACME, true), changes: useBillingChanges(ME) }), { wrapper: provider() });
  await act(/** Make Bob an owner. */ async () => { await hook.result.current.changes.setRole.mutateAsync({ organizationId: ACME, userId: "bob", role: "owner" }); });
  act(/** End the write's one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  await waitFor(() => expect(hook.result.current.read.isSuccess).toBe(true));
  return hook;
}

it("keeps an expired role change through a display-name change on the same member", /** Only the role it set can end the fallback. */ async () => {
  const hook = await makeBobOwnerAndExpire();

  replica.detail = { ...ACME_DETAIL, members: [ACME_DETAIL.members[0], { ...ACME_DETAIL.members[1], user: { displayName: "Robert" } }] };
  hook.rerender();

  expect(hook.result.current.read.data?.members.find(/** Bob's row. */ (each) => each.userId === "bob")).toMatchObject({ role: "owner" });
});

it("lets go of an expired role change once the replica no longer lists that member", /** The role it set has moved to nothing. */ async () => {
  const hook = await makeBobOwnerAndExpire();

  replica.detail = { ...ACME_DETAIL, members: [ACME_DETAIL.members[0]] };
  hook.rerender();

  expect(hook.result.current.read.data?.members.map(/** Each member's id. */ (each) => each.userId)).toEqual([ME]);
});

it("keeps an accepted invitation gone until the replica lists the organization and drops the invitation, then lets go",/** The organization and invitation lists are separate reads. */ async () => {
  const org = { organizationId: "new", name: "Newco", kind: "shared", createdAt: T0 };
  replica.usable = [];
  replica.received = [{ invitationId: "inv-9", organizationId: "new", email: "me@example.test", role: "member", invitedBy: "cat", createdAt: T0, organization: org }];
  vi.mocked(acceptInvitation).mockResolvedValue({ organizationId: "new", name: "Newco", kind: "shared", role: "member" });
  const { result, rerender } = renderHook(/** The list read and the changes. */ () => ({ read: useBillingOrganizations(ME, "me@example.test"), changes: useBillingChanges(ME) }), { wrapper: provider() });
  await act(/** Accept the invitation. */ async () => { await result.current.changes.accept.mutateAsync("inv-9"); });

  replica.usable = [{ ...org, members: [member("new", ME, "member")] }];
  rerender();

  expect(result.current.read.data?.invitations).toEqual([]);

  replica.received = [];
  rerender();
  replica.usable = [];
  rerender();

  expect(result.current.read.data?.organizations).toEqual([]);
});
