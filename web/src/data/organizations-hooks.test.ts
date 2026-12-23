import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { clearPendingWrites, PENDING_WRITE_MS } from "@/lib/pending-writes";
import { ZERO_PENDING } from "@/lib/zero-connection";

import { acceptInvitation, createBillingOrganization, fetchBillingMembers, fetchBillingOrganizations, inviteToOrganization, setMemberRole } from "./organizations-client";
import { billingFromZero, billingOrganizationKeys, membersFromZero, useBillingChanges, useBillingMembers, useBillingOrganizations } from "./organizations-hooks";

/** The replica answers each case holds. */
const replica = vi.hoisted(/** The replica answers each case holds. */ () => ({ detail: undefined as unknown, invitations: [] as unknown, usable: undefined as unknown, received: undefined as unknown }));

vi.mock("@/lib/zero-reads", /** Mock the four organization reads beside the real module. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroUsableOrganizations: /** The organizations this case holds. */ () => replica.usable,
  useZeroReceivedInvitations: /** The invitations this case holds. */ () => replica.received,
  useZeroOrganizationDetail: /** The organization detail this case holds. */ () => replica.detail,
  useZeroOrganizationInvitations: /** The organization's invitations this case holds. */ () => replica.invitations,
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
  replica.invitations = [];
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
  };
  const invitations = [{ invitationId: "i1", organizationId: "acme", email: "carol@example.test", role: "member", invitedBy: "ann", createdAt: T0 }];

  const mapped = membersFromZero(detail, invitations);

  expect(mapped.members).toEqual([{ userId: ME, displayName: "Me", role: "owner" }, { userId: "ghost", displayName: null, role: "member" }]);
  expect(mapped.invitations).toEqual([{ invitationId: "i1", email: "carol@example.test", role: "member" }]);
});

/** Acme's replica detail: the viewer as owner and Bob as a member. */
const ACME_DETAIL = {
  organizationId: ACME, name: "Acme", kind: "shared", createdAt: T0,
  members: [{ ...member(ACME, ME, "owner"), user: { displayName: "Me" } }, { ...member(ACME, "bob", "member"), user: { displayName: "Bob" } }],
};
const CAROL = { invitationId: "inv-2", email: "carol@example.test", role: "member" as const };

/** One query client's provider for a rendered hook, a fresh one unless *client* is given. */
function provider(client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })) {
  /** Wrap the hook in the client. */
  function Wrapper({ children }: { children: ReactNode }) { return createElement(QueryClientProvider, { client }, children); }
  return Wrapper;
}

it("waits for the invitations, then takes members and invitations both from REST when the replica cannot list them", /** One card never mixes the two sources. */ async () => {
  const fromRest = { members: [{ userId: "cat", displayName: "Cat", role: "owner" as const }], invitations: [CAROL] };
  vi.mocked(fetchBillingMembers).mockResolvedValue(fromRest);
  replica.detail = ACME_DETAIL;
  replica.invitations = ZERO_PENDING;
  const { result, rerender } = renderHook(/** The members read alone. */ () => useBillingMembers(ACME, true), { wrapper: provider() });
  expect([result.current.data, result.current.isPending]).toEqual([undefined, true]);
  expect(fetchBillingMembers).not.toHaveBeenCalled();

  replica.invitations = undefined;
  rerender();

  await waitFor(() => expect(result.current.data).toEqual(fromRest));
});

it("reads REST at once when the replica cannot list the members, though the invitations still wait", /** REST gives both, so waiting would only delay the card. */ async () => {
  const fromRest = { members: [{ userId: "cat", displayName: "Cat", role: "owner" as const }], invitations: [CAROL] };
  vi.mocked(fetchBillingMembers).mockResolvedValue(fromRest);
  replica.detail = undefined;
  replica.invitations = ZERO_PENDING;

  const { result } = renderHook(/** The members read alone. */ () => useBillingMembers(ACME, true), { wrapper: provider() });

  await waitFor(() => expect(result.current.data).toEqual(fromRest));
});

it.each([
  ["the members are withdrawn while the invitations wait", { zeroReadRevokedAt: T0 }, ZERO_PENDING],
  ["the invitations are withdrawn after the members came back", ACME_DETAIL, { zeroReadRevokedAt: T0 }],
])("hides cached members and asks REST once when %s", /** Either read's withdrawal masks what REST answered before it. */ async (_case, detail, invitations) => {
  vi.mocked(fetchBillingMembers).mockReturnValue(new Promise(() => {}));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(billingOrganizationKeys.members(ACME), { members: [{ userId: "old", displayName: "Old", role: "owner" }], invitations: [] });
  replica.detail = detail;
  replica.invitations = invitations;

  const { result } = renderHook(/** The members read alone. */ () => useBillingMembers(ACME, true), { wrapper: provider(client) });

  await waitFor(() => expect(fetchBillingMembers).toHaveBeenCalledTimes(1));
  expect(result.current.data).toBeUndefined();
});

it("asks REST again when the invitations are withdrawn after REST answered for the members", /** The later withdrawal is the boundary, as for plugin cards. */ async () => {
  const first = { members: [{ userId: "old", displayName: "Old", role: "owner" as const }], invitations: [] };
  vi.mocked(fetchBillingMembers).mockResolvedValueOnce(first).mockReturnValue(new Promise(() => {}));
  replica.detail = { zeroReadRevokedAt: Date.now() };
  const { result, rerender } = renderHook(/** The members read alone. */ () => useBillingMembers(ACME, true), { wrapper: provider() });
  await waitFor(() => expect(result.current.data).toEqual(first));

  replica.invitations = { zeroReadRevokedAt: Date.now() + 1 };
  rerender();

  await waitFor(() => expect(fetchBillingMembers).toHaveBeenCalledTimes(2));
  expect(result.current.data).toBeUndefined();
});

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
  vi.mocked(fetchBillingMembers).mockResolvedValue({ members: membersFromZero(ACME_DETAIL, []).members, invitations: [CAROL] });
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
