import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Identity } from "@/contracts";
import { billingOrganizationKeys } from "@/data/organizations-hooks";
import { apiUrl } from "@/data/test-support";
import { clearPendingWrites } from "@/lib/pending-writes";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { queryMarkStates, type ReadMode } from "@/test/query-mark-states";
import type { ZeroBillingDetail, ZeroBillingOrganization, ZeroReceivedInvitation } from "@/lib/zero-reads";

import { Organizations } from "./organizations";

/** The replica answers this test holds, set per case; `usableReads` and `detailReads` record each read's switch. */
const replica = vi.hoisted(/** The replica answers this test holds. */ () => ({
  usable: [] as ZeroBillingOrganization[] | undefined,
  usableReads: [] as boolean[],
  received: [] as ZeroReceivedInvitation[] | undefined,
  detail: {} as Record<string, ZeroBillingDetail | undefined>,
  detailReads: [] as { id: string | undefined; enabled: boolean }[],
}));

vi.mock("@/lib/zero-reads", /** Mock the four organization reads beside the real module. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroUsableOrganizations: /** The organizations this test holds. */ (enabled: boolean) => {
    replica.usableReads.push(enabled);
    return enabled ? replica.usable : undefined;
  },
  useZeroReceivedInvitations: /** The invitations this test holds. */ (enabled: boolean) => (enabled ? replica.received : undefined),
  useZeroOrganizationDetail: /** One organization's detail this test holds. */ (id: string | undefined, enabled: boolean) => {
    replica.detailReads.push({ id, enabled });
    return id && enabled ? replica.detail[id] : undefined;
  },
  useZeroOrganizationInvitations: /** The invitations of the detail this test holds. */ (id: string | undefined, enabled: boolean) =>
    (id && enabled ? replica.detail[id]?.invitations : undefined),
}));

const IDENTITY = { ...identityStore.PRESETS.contributor, email: "me@example.test" };
const ME = IDENTITY.userId;
const ACME = "11111111-1111-4111-8111-111111111111";
const HOME = "22222222-2222-4222-8222-222222222222";
const INTERNAL = "33333333-3333-4333-8333-333333333333";
const T0 = 1_700_000_000_000;

/** A fetch response stub with the given JSON body and status. */
function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: /** The response body. */ async () => payload } as Response;
}

/** A fetch stub that fails the test if the page reads over REST. */
function noFetch() {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** One organization as the replica lists it, with the viewer's own member row (none for *role* undefined). */
function usable(organizationId: string, name: string, kind: string, role?: "owner" | "member"): ZeroBillingOrganization {
  return {
    organizationId, name, kind, createdAt: T0,
    members: role ? [{ organizationId, userId: ME, role, createdAt: T0 }] : [],
  };
}

/** Acme's detail: the viewer in *role*, Bob a member, and one pending invitation to Carol. */
function acmeDetail(role: "owner" | "member"): ZeroBillingDetail {
  return {
    ...usable(ACME, "Acme", "shared"),
    members: [
      { organizationId: ACME, userId: ME, role, createdAt: T0, user: { displayName: "Me" } },
      { organizationId: ACME, userId: "bob", role: "member", createdAt: T0 + 1, user: { displayName: "Bob" } },
    ],
    invitations: [{ invitationId: "inv-1", organizationId: ACME, email: "carol@example.test", role: "member", invitedBy: ME, createdAt: T0 }],
  };
}

/** The section in a fresh query client with retries off, signed in as *identity* (the contributor with an email by default). */
function open(identity: Identity = IDENTITY) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return {
    client,
    ui: <QueryClientProvider client={client}><IdentityProvider initialIdentity={identity}><Organizations /></IdentityProvider></QueryClientProvider>,
  };
}

/** Renders the section as *identity*. */
function mount(identity: Identity = IDENTITY) {
  render(open(identity).ui);
}

/** Put Acme in the replica with the viewer in *role*. */
function holdAcme(role: "owner" | "member") {
  replica.usable = [usable(ACME, "Acme", "shared", role)];
  replica.detail = { [ACME]: acmeDetail(role) };
}

beforeEach(/** Start each case with an empty replica, signed in. */ () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  replica.usable = [];
  replica.received = [];
  replica.detail = {};
  replica.usableReads = [];
  replica.detailReads = [];
});

afterEach(/** Restore globals and drop writes a case left pending. */ () => {
  vi.unstubAllGlobals();
  clearPendingWrites();
});

it("gives an owner the invite form, role selects, Remove and Withdraw, with no REST read", /** An owner's controls come from the replica. */ () => {
  const fetchMock = noFetch();
  holdAcme("owner");

  mount();

  const acme = screen.getByRole("article", { name: "Organization Acme" });
  expect(within(acme).getByRole("textbox", { name: "Invite by email" })).toBeInTheDocument();
  expect(within(acme).getByRole("combobox", { name: "Role of Bob in Acme" })).toBeInTheDocument();
  expect(within(acme).getByRole("button", { name: "Remove Bob from Acme" })).toBeInTheDocument();
  expect(within(acme).getByRole("button", { name: "Leave Acme" })).toBeInTheDocument();
  expect(within(acme).getByRole("button", { name: "Withdraw invitation to carol@example.test" })).toBeInTheDocument();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("gives a plain member nothing but Leave, though the invitations are listed", /** The server refuses a member's owner moves, so the page offers none. */ () => {
  noFetch();
  holdAcme("member");

  mount();

  const acme = screen.getByRole("article", { name: "Organization Acme" });
  expect(within(acme).getByText("carol@example.test")).toBeInTheDocument();
  expect(within(acme).getByRole("button", { name: "Leave Acme" })).toBeInTheDocument();
  expect(within(acme).queryByRole("textbox", { name: "Invite by email" })).toBeNull();
  expect(within(acme).queryByRole("combobox")).toBeNull();
  expect(within(acme).queryByRole("button", { name: /^Remove / })).toBeNull();
  expect(within(acme).queryByRole("button", { name: /^Withdraw / })).toBeNull();
});

it("lists a personal and the internal organization with no member read and no controls", /** Both refuse every membership change; the internal list is a 404. */ () => {
  const fetchMock = noFetch();
  replica.usable = [usable(HOME, "Personal", "personal", "owner"), usable(INTERNAL, "Standard Environments", "internal")];

  mount();

  expect(screen.getByRole("article", { name: "Organization Personal" })).toBeInTheDocument();
  const internal = screen.getByRole("article", { name: "Organization Standard Environments" });
  expect(within(internal).queryByRole("button")).toBeNull();
  expect(screen.queryByRole("button", { name: /^Leave / })).toBeNull();
  expect(replica.detailReads.filter((read) => read.enabled)).toEqual([]);
  expect(fetchMock).not.toHaveBeenCalled();
});

it("reads REST when the replica cannot answer, and shows the same card", /** REST's role and members map to the replica's shape. */ async () => {
  replica.usable = undefined;
  replica.received = undefined;
  const fetchMock = vi.fn(async (url: string) => {
    if (url === apiUrl("/organizations")) {
      return response({ organizations: [{ organization_id: ACME, name: "Acme", kind: "shared", role: "owner" }], invitations: [] });
    }
    return response({
      members: [{ user_id: ME, display_name: "Me", role: "owner" }, { user_id: "bob", display_name: "Bob", role: "member" }],
      invitations: [],
    });
  });
  vi.stubGlobal("fetch", fetchMock);

  mount();

  const acme = await screen.findByRole("article", { name: "Organization Acme" });
  expect(await within(acme).findByRole("button", { name: "Remove Bob from Acme" })).toBeInTheDocument();
  expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([apiUrl("/organizations"), apiUrl(`/organizations/${ACME}/members`)]);
});

it("reads the list over REST when the identity has no email, since the browser cannot run `received` without one", /** Local dev-header sign-in has no session email, and an empty `received` would hide every invitation. */ async () => {
  replica.usable = [usable(HOME, "Personal", "personal", "owner")];
  replica.received = [];
  const fetchMock = vi.fn().mockResolvedValue(response({
    organizations: [{ organization_id: HOME, name: "Personal", kind: "personal", role: "owner" }],
    invitations: [{ invitation_id: "inv-9", organization_id: ACME, organization_name: "Acme", invited_by_name: "Cat", role: "member" }],
  }));
  vi.stubGlobal("fetch", fetchMock);

  mount(identityStore.PRESETS.contributor);

  expect(await screen.findByRole("button", { name: "Accept invitation to Acme" })).toBeInTheDocument();
  expect(fetchMock.mock.calls.map(/** Each URL read. */ (call) => call[0])).toEqual([apiUrl("/organizations")]);
});

it("wraps a long unbroken name, member name and invited email inside the card", /** A 300-character name overflowed its card in the page walk; jsdom lays out nothing, so this pins the class. */ () => {
  replica.usable = [usable(ACME, "L".repeat(300), "shared", "owner")];
  replica.detail[ACME] = acmeDetail("owner");
  noFetch();
  mount();

  const card = screen.getByRole("article", { name: `Organization ${"L".repeat(300)}` });
  expect(within(card).getByRole("heading", { level: 2 })).toHaveClass("[overflow-wrap:anywhere]");
  expect(within(card).getByText("Bob")).toHaveClass("[overflow-wrap:anywhere]");
  expect(within(card).getByText("carol@example.test")).toHaveClass("[overflow-wrap:anywhere]");
});

/** A REST-only stub whose reads always return Acme with Bob and an invitation to Carol, however many writes succeed. */
function staleRest() {
  replica.usable = undefined;
  replica.received = undefined;
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "DELETE") return response(null, 204);
    if (url === apiUrl("/organizations")) {
      return response({ organizations: [{ organization_id: ACME, name: "Acme", kind: "shared", role: "owner" }], invitations: [] });
    }
    return response({
      members: [{ user_id: ME, display_name: "Me", role: "owner" }, { user_id: "bob", display_name: "Bob", role: "member" }],
      invitations: [{ invitation_id: "inv-1", email: "carol@example.test", role: "member" }],
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return {
    /** How many times *path* was read. */
    reads: (path: string) => fetchMock.mock.calls.filter(/** Reads of this path. */ ([url]) => url === apiUrl(path)).length,
  };
}

/** Let the answer of a request that just went out reach the page. */
const settle = () => new Promise<void>(/** Wait one macrotask. */ (done) => { setTimeout(done, 0); });

it("keeps a removed member and a withdrawn invitation gone while only REST answers, and REST is still stale", /** With no replica row a removal has not landed, so its answer stays shown. */ async () => {
  const rest = staleRest();
  const user = userEvent.setup();
  mount();

  await user.click(await screen.findByRole("button", { name: "Remove Bob from Acme" }));
  await waitFor(/** The members were read again. */ () => expect(rest.reads(`/organizations/${ACME}/members`)).toBeGreaterThanOrEqual(2));
  await settle();
  expect(screen.queryByRole("button", { name: "Remove Bob from Acme" })).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Withdraw invitation to carol@example.test" }));
  await waitFor(/** The members were read again after the withdrawal. */ () => expect(rest.reads(`/organizations/${ACME}/members`)).toBeGreaterThanOrEqual(3));
  await settle();
  expect(screen.queryByRole("button", { name: "Withdraw invitation to carol@example.test" })).not.toBeInTheDocument();
});

it("keeps a left organization gone while only REST answers, and REST is still stale", /** With no replica row, leaving has not landed, so the card stays gone. */ async () => {
  const rest = staleRest();
  const user = userEvent.setup();
  mount();

  await user.click(await screen.findByRole("button", { name: "Leave Acme" }));
  await waitFor(/** The list was read again. */ () => expect(rest.reads("/organizations")).toBeGreaterThanOrEqual(2));
  await settle();

  expect(screen.queryByRole("article", { name: "Organization Acme" })).not.toBeInTheDocument();
});

it("opens no replica read of the list when the identity has no email, since REST answers it", /** The replica's organizations would never be used there. */ () => {
  noFetch().mockResolvedValue(response({ organizations: [], invitations: [] }));

  mount(identityStore.PRESETS.contributor);

  expect(replica.usableReads.length).toBeGreaterThan(0);
  expect(replica.usableReads.every(/** Each read was off. */ (enabled) => !enabled)).toBe(true);
});

it("opens with the create form and no explanatory note above it", /** The in-app guide carries the explanation; the page shows no unrequested text. */ () => {
  replica.usable = [usable(HOME, "Personal", "personal", "owner")];
  noFetch();

  mount();

  expect(screen.getByRole("heading", { name: "Create an organization" })).toBeInTheDocument();
  expect(screen.queryByText(/who pays for compute/i)).not.toBeInTheDocument();
});

it.each(["owner", "member"] as const)("hides the create form from a shared organization's %s", /** A person can be in only one, so the server would refuse a second. */ (role) => {
  noFetch();
  holdAcme(role);

  mount();

  expect(screen.getByRole("article", { name: "Organization Acme" })).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Create an organization" })).toBeNull();
});

it("holds the create form back until the list answers", /** Shown sooner, it would vanish again for someone in a shared organization. */ () => {
  serve("pending");

  mount();

  expect(screen.getByText("Loading…")).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Create an organization" })).toBeNull();
});

it("states a message once when the list read and a write fail with the same one", /** An API that is down fails both, and the single error line must not repeat itself. */ async () => {
  replica.usable = undefined;
  replica.received = undefined;
  const fetchMock = vi.fn().mockResolvedValue(response({ detail: "the API is down" }, 503));
  vi.stubGlobal("fetch", fetchMock);
  const user = userEvent.setup();
  mount();

  await screen.findByRole("alert");
  await user.type(screen.getByRole("textbox", { name: "Organization name" }), "Acme");
  await user.click(screen.getByRole("button", { name: "Create organization" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Create organization" })).toBeEnabled());

  expect((fetchMock.mock.calls.at(-1)?.[1] as RequestInit).method).toBe("POST");
  expect(screen.getByRole("alert").textContent).toBe("the API is down");
});

it("invites an email in a role, and keeps what was typed when the server refuses", /** A 422's validation message shows and the field is not cleared. */ async () => {
  const refusal = { detail: [{ type: "email_shape", loc: ["body", "email"], msg: "needs a name, an @ and a domain" }] };
  const fetchMock = vi.fn().mockResolvedValue(response(refusal, 422));
  vi.stubGlobal("fetch", fetchMock);
  holdAcme("owner");
  const user = userEvent.setup();
  mount();

  const field = screen.getByRole("textbox", { name: "Invite by email" });
  await user.type(field, "dave@example");
  await user.selectOptions(screen.getByRole("combobox", { name: "Invitation role" }), "owner");
  await user.click(screen.getByRole("button", { name: "Invite" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(/^needs a name, an @ and a domain$/);
  const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  expect(url).toBe(apiUrl(`/organizations/${ACME}/invitations`));
  expect(JSON.parse(String(init.body))).toEqual({ email: "dave@example", role: "owner" });
  expect(field).toHaveValue("dave@example");
});

/** A fetch stub whose POST answers only when the returned function is called, and whose other calls answer 204. */
function holdPost() {
  let release!: (reply: Response) => void;
  const reply = new Promise<Response>(/** Wait for the test to answer. */ (resolve) => { release = resolve; });
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => (init?.method === "POST" ? reply : response(null, 204))));
  return release;
}

it("keeps a create pending when its name is edited, and shows its refusal when it ends", /** Editing the field must neither free the button nor drop the running request's outcome. */ async () => {
  const release = holdPost();
  const user = userEvent.setup();
  mount();

  const field = screen.getByRole("textbox", { name: "Organization name" });
  await user.type(field, "Acme");
  await user.click(screen.getByRole("button", { name: "Create organization" }));
  await user.type(field, "2");

  expect(screen.getByRole("button", { name: "Creating…" })).toBeDisabled();
  release(response({ detail: "name taken" }, 409));
  expect(await screen.findByRole("alert")).toHaveTextContent("name taken");
  expect(field).toHaveValue("Acme2");
});

/** Put a pending invitation from Acme to the viewer in the replica. */
function holdReceived() {
  replica.received = [{
    invitationId: "inv-9", organizationId: ACME, email: "me@example.test", role: "member", invitedBy: "cat", createdAt: T0,
    organization: { organizationId: ACME, name: "Acme", kind: "shared", createdAt: T0 }, inviter: { displayName: "Cat" },
  }];
}

it("keeps a create pending when another action resets the changes", /** A running request keeps its button and its outcome across another button's click. */ async () => {
  const release = holdPost();
  holdReceived();
  const user = userEvent.setup();
  mount();

  await user.type(screen.getByRole("textbox", { name: "Organization name" }), "Newco");
  await user.click(screen.getByRole("button", { name: "Create organization" }));
  await user.click(screen.getByRole("button", { name: "Accept invitation to Acme" }));

  expect(screen.getByRole("button", { name: "Creating…" })).toBeDisabled();
  release(response({ detail: "name taken" }, 409));
  expect(await screen.findByRole("alert")).toHaveTextContent("name taken");
});

it("keeps an invite pending when its address is edited, and shows its refusal when it ends", /** The invite field follows the create field's rule. */ async () => {
  const release = holdPost();
  holdAcme("owner");
  const user = userEvent.setup();
  mount();

  const field = screen.getByRole("textbox", { name: "Invite by email" });
  await user.type(field, "dave@example.test");
  await user.click(screen.getByRole("button", { name: "Invite" }));
  await user.type(field, "x");

  expect(screen.getByRole("button", { name: "Invite" })).toBeDisabled();
  release(response({ detail: "that email is already invited" }, 409));
  expect(await screen.findByRole("alert")).toHaveTextContent("that email is already invited");
  expect(field).toHaveValue("dave@example.testx");
});

it("changes a role, removes a member and withdraws an invitation through their routes",/** Each owner act is one request to its own route. */ async () => {
  const fetchMock = vi.fn().mockResolvedValue(response(null, 204));
  vi.stubGlobal("fetch", fetchMock);
  holdAcme("owner");
  const user = userEvent.setup();
  mount();

  await user.selectOptions(screen.getByRole("combobox", { name: "Role of Bob in Acme" }), "owner");
  await user.click(screen.getByRole("button", { name: "Remove Bob from Acme" }));
  await user.click(screen.getByRole("button", { name: "Withdraw invitation to carol@example.test" }));

  await waitFor(/** All three requests went out. */ () => expect(fetchMock).toHaveBeenCalledTimes(3));
  const calls = fetchMock.mock.calls.map(([url, init]) => [(init as RequestInit).method, url]);
  expect(calls).toEqual([
    ["PUT", apiUrl(`/organizations/${ACME}/members/bob`)],
    ["DELETE", apiUrl(`/organizations/${ACME}/members/bob`)],
    ["DELETE", apiUrl(`/organizations/${ACME}/invitations/inv-1`)],
  ]);
  expect(JSON.parse(String((fetchMock.mock.calls[0][1] as RequestInit).body))).toEqual({ role: "owner" });
});

it("shows the server's reason when the last owner tries to leave", /** The last-owner rule lives in the API; the page only shows its 409. */ async () => {
  const fetchMock = vi.fn().mockResolvedValue(response({ detail: "an organization needs an owner who can sign in" }, 409));
  vi.stubGlobal("fetch", fetchMock);
  holdAcme("owner");
  const user = userEvent.setup();
  mount();

  await user.click(screen.getByRole("button", { name: "Leave Acme" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("an organization needs an owner who can sign in");
  expect((fetchMock.mock.calls[0][1] as RequestInit).method).toBe("DELETE");
  expect(fetchMock.mock.calls[0][0]).toBe(apiUrl(`/organizations/${ACME}/members/${ME}`));
});

it("lists a received invitation, and shows WorkOS's refusal when accepting fails", /** Accept needs a verified email; its 503 detail reaches the page. */ async () => {
  const fetchMock = vi.fn().mockResolvedValue(response({ detail: "WorkOS could not confirm your email" }, 503));
  vi.stubGlobal("fetch", fetchMock);
  holdReceived();
  const user = userEvent.setup();
  mount();

  await user.click(screen.getByRole("button", { name: "Accept invitation to Acme" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("WorkOS could not confirm your email");
  expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/organizations/invitations/inv-9/accept"));
  expect((fetchMock.mock.calls[0][1] as RequestInit).method).toBe("POST");
});

it("names who sent a received invitation, and declines it through its route until the replica drops it", /** Decline joins nothing; the row stays gone while the replica lags. */ async () => {
  const fetchMock = vi.fn().mockResolvedValue(response(null, 204));
  vi.stubGlobal("fetch", fetchMock);
  holdReceived();
  const user = userEvent.setup();
  mount();

  expect(screen.getByText("invited by Cat")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Decline invitation to Acme" }));

  await waitFor(/** The declined invitation leaves the page. */ () =>
    expect(screen.queryByRole("button", { name: "Accept invitation to Acme" })).toBeNull());
  expect(fetchMock.mock.calls.map(([url, init]) => [(init as RequestInit).method, url]))
    .toEqual([["POST", apiUrl("/organizations/invitations/inv-9/decline")]]);
});

it("keeps a created organization on screen, its form gone, while the replica still lacks it", /** A write's answer outlives a lagging replica. */ async () => {
  const fetchMock = vi.fn().mockResolvedValue(response({ organization_id: ACME, name: "Acme", kind: "shared", role: "owner" }, 201));
  vi.stubGlobal("fetch", fetchMock);
  const user = userEvent.setup();
  mount();

  expect(screen.getByRole("button", { name: "Create organization" })).toBeDisabled();
  await user.type(screen.getByRole("textbox", { name: "Organization name" }), "  Acme  ");
  await user.click(screen.getByRole("button", { name: "Create organization" }));

  expect(await screen.findByRole("article", { name: "Organization Acme" })).toBeInTheDocument();
  expect(JSON.parse(String((fetchMock.mock.calls[0][1] as RequestInit).body))).toEqual({ name: "Acme" });
  expect(screen.queryByRole("textbox", { name: "Organization name" })).toBeNull();
});

/** Answer the organizations read as *mode* says. */
function serve(mode: ReadMode) {
  replica.usable = undefined;
  replica.received = undefined;
  const answered = response({ organizations: [{ organization_id: HOME, name: "Personal", kind: "personal", role: "owner" }], invitations: [] });
  const failed = response({ detail: "Server error" }, 500);
  if (mode === "pending") vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => undefined)));
  else if (mode === "answered") vi.stubGlobal("fetch", vi.fn().mockResolvedValue(answered));
  else if (mode === "failed") vi.stubGlobal("fetch", vi.fn().mockResolvedValue(failed));
  else vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(answered).mockResolvedValue(failed));
}

/** How each row of the shared mark table puts the organizations read in its state. */
const MARK_STATES = queryMarkStates({
  serve,
  open,
  key: billingOrganizationKeys.own(ME),
  url: "/settings?section=organizations",
  loaded: /** The listed organization. */ () => screen.findByRole("article", { name: "Organization Personal" }),
  failed: /** The read's failure line. */ () => screen.findByRole("alert"),
});

it("has an arrangement for every settings-organizations row of the mark table", /** Each table row is run. */ () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-organizations").map((row) => row.state).sort());
});

it.each(markCases("settings-organizations"))("sends $marks page_load with $state", /** The mark follows the content shown. */ async ({ state, marks }) => {
  visitFresh("/settings?section=organizations");
  await MARK_STATES[state]!();
  if (marks) await waitFor(/** The one content mark. */ () => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
