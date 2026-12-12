import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { peopleKeys } from "@/data/people-hooks";
import { apiUrl } from "@/data/test-support";
import { IdentityProvider } from "@/lib/identity";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { queryMarkStates, type ReadMode } from "@/test/query-mark-states";

import { People } from "./people";

function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
}

const minutesAgo = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

const NO_LINKS = { github_username: null, linkedin_url: null, website_url: null };
// A WorkOS sign-in's account before its user saves a profile or opens the Profile section.
const NEW_ACCOUNT = "7b1c2f6e-0000-4000-8000-000000000001";

// `PeopleRead` as routers/people.py serializes it.
function peopleBody(deletionSync: unknown = null) {
  return {
    people: [
      { ...NO_LINKS, user_id: "user_owner", display_name: "Owner", email: "owner@example.com", has_identity: true, role: "admin", is_active: true, created_at: minutesAgo(9000) },
      { user_id: "user_amy", display_name: "Amy", email: "amy@example.com", github_username: "amy", linkedin_url: "https://www.linkedin.com/in/amy", website_url: "https://amy.example", has_identity: true, role: "contributor", is_active: true, created_at: minutesAgo(120) },
      { ...NO_LINKS, user_id: "user_ben", display_name: "Ben", email: "ben@example.com", has_identity: true, role: "dev", is_active: true, created_at: minutesAgo(60) },
      { ...NO_LINKS, user_id: "user_lab", display_name: "Lab", email: null, has_identity: true, role: "lab", is_active: true, created_at: minutesAgo(30) },
      { ...NO_LINKS, user_id: NEW_ACCOUNT, display_name: null, email: null, has_identity: true, role: "lab", is_active: true, created_at: minutesAgo(5) },
    ],
    deletion_sync: deletionSync,
  };
}

// `InvitationRead`: the recorded WorkOS Staging invitation (tests/fixtures/workos_invitations/send.json) as the API returns it.
const PENDING = {
  id: "invitation_01TESTINVITATION0000000000",
  email: "friend@example.com",
  state: "pending",
  expires_at: "2026-10-04T18:56:47.973Z",
  created_at: "2026-09-27T18:56:47.937Z",
};

type Route = (init?: RequestInit) => Response;

/** Answers by method and path under the People API; anything else fails the test. */
function serve(routes: Record<string, Route>) {
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const path = url.slice(apiUrl("/admin/people").length) || "/";
    const route = routes[`${init?.method ?? "GET"} ${path}`];
    if (!route) throw new Error(`unexpected ${init?.method ?? "GET"} ${path}`);
    return route(init);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const base = (overrides: Record<string, Route> = {}): Record<string, Route> => ({
  "GET /": () => response(peopleBody()),
  "GET /invitations": () => response([]),
  ...overrides,
});

/** The page in a fresh query client with retries off, ready to render. */
function open(openSignUp = false, verified = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const body = <People openSignUp={openSignUp} />;
  return { ui: <QueryClientProvider client={client}>{verified ? <IdentityProvider initialIdentity={{ userId: "owner", role: "admin", displayName: "Owner", canReview: false }}>{body}</IdentityProvider> : body}</QueryClientProvider>, client };
}

/** Renders the page in a fresh query client and returns that client. */
function mount(openSignUp = false, verified = false) {
  const { ui, client } = open(openSignUp, verified);
  render(ui);
  return client;
}

const row = (name: string) => screen.getByRole("cell", { name: new RegExp(name) }).closest("tr")!;

afterEach(() => vi.unstubAllGlobals());

describe("People", () => {
  it("offers Dev only between contributor and dev; the owner and lab rows have no toggle", async () => {
    serve(base());
    mount();

    await screen.findByText("Amy");
    expect(within(row("Amy")).getByRole("button", { name: "Make dev" })).toBeInTheDocument();
    expect(within(row("Ben")).getByRole("button", { name: "Remove dev" })).toBeInTheDocument();
    expect(within(row("Owner")).queryByRole("button")).toBeNull();
    expect(within(row("Owner")).getByText("admin")).toBeInTheDocument();
    expect(within(row("Lab")).queryByRole("button")).toBeNull();
  });

  it("says only the owner spends the owner's keys, not the platform's", async () => {
    serve(base());
    mount(true, true);

    const intro = (await screen.findByText(/Anyone can sign up/)) as HTMLElement;
    expect(intro).toHaveTextContent("or spend the owner's keys.");
    expect(intro).toHaveTextContent("Only you send WorkOS invitations from People");
    expect(intro).not.toHaveTextContent(/platform/i);
    expect(screen.getByText("Invitations send a sign-up link and grant no extra role.")).toBeInTheDocument();
  });

  it("does not promise open sign-up on an invite-only deployment", () => {
    serve(base());
    mount(false, true);

    expect(screen.getByText(/Access is by invitation/)).toBeInTheDocument();
    expect(screen.queryByText(/Anyone can sign up/)).toBeNull();
  });

  it("does not describe local fixture sign-in as invite-only", () => {
    serve(base());
    mount(false);

    expect(screen.queryByText(/Access is by invitation/)).toBeNull();
    expect(screen.queryByText(/Anyone can sign up/)).toBeNull();
  });

  it("shows Unnamed and no email, never the account id, for an account with neither", async () => {
    serve(base());
    mount();

    const unnamed = (await screen.findByText("Unnamed")).closest("tr")!;
    expect(within(unnamed).getByText("no email")).toBeInTheDocument();
    expect(within(row("Lab")).getByText("no email")).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "People" });
    expect(table).not.toHaveTextContent(NEW_ACCOUNT);
    expect(table).not.toHaveTextContent("user_lab");
  });

  it("says no WorkOS account for an account with no sign-in identity, and keeps no email for one with", async () => {
    serve(base({
      "GET /": () => response({
        people: [
          { ...NO_LINKS, user_id: "dev-contributor", display_name: "Fixture", email: null, has_identity: false, role: "dev", is_active: true, created_at: minutesAgo(90) },
          { ...NO_LINKS, user_id: "importer", display_name: "importer (import)", email: null, has_identity: false, role: "admin", is_active: true, created_at: minutesAgo(60) },
          { ...NO_LINKS, user_id: NEW_ACCOUNT, display_name: null, email: null, has_identity: true, role: "dev", is_active: true, created_at: minutesAgo(5) },
        ],
        deletion_sync: null,
      }),
    }));
    mount();

    expect(within((await screen.findByText("Fixture")).closest("tr")!).getByText("no WorkOS account")).toBeInTheDocument();
    expect(within(screen.getByText("importer (import)").closest("tr")!).getByText("no WorkOS account")).toBeInTheDocument();
    expect(screen.queryByText(/dev login/)).toBeNull();
    expect(within(screen.getByText("Unnamed").closest("tr")!).getByText("no email")).toBeInTheDocument();
  });

  it("links each account's GitHub, LinkedIn and website", async () => {
    serve(base());
    mount();

    await screen.findByText("Amy");
    const links = within(row("Amy")).getAllByRole("link");
    expect(links.map((link) => [link.textContent, link.getAttribute("href")])).toEqual([
      ["GitHub", "https://github.com/amy"],
      ["LinkedIn", "https://www.linkedin.com/in/amy"],
      ["Website", "https://amy.example"],
    ]);
    for (const link of links) expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(within(row("Ben")).queryByRole("link")).toBeNull();
  });

  it("grants dev through the role route and reloads the list", async () => {
    let reads = 0;
    const fetchMock = serve(base({
      "GET /": () => { reads += 1; return response(peopleBody()); },
      "PUT /user_amy/role": () => response({ ...peopleBody().people[1], role: "dev" }),
    }));
    mount();

    await userEvent.setup().click(await screen.findByRole("button", { name: "Make dev" }));

    const put = fetchMock.mock.calls.find(([, init]) => init?.method === "PUT")!;
    expect(put[0]).toBe(apiUrl("/admin/people/user_amy/role"));
    expect(put[1]).toMatchObject({ method: "PUT", body: JSON.stringify({ role: "dev" }) });
    await vi.waitFor(() => expect(reads).toBe(2));
  });

  it("marks cached role labels stale after a role change", async () => {
    serve(base({
      "PUT /user_amy/role": () => response({ ...peopleBody().people[1], role: "dev" }),
    }));
    const client = mount();
    const names = ["person-names", "user_amy"];
    client.setQueryData(names, new Map());

    await userEvent.setup().click(await screen.findByRole("button", { name: "Make dev" }));

    await vi.waitFor(() => expect(client.getQueryState(names)?.isInvalidated).toBe(true));
  });

  it("shows the server's refusal", async () => {
    serve(base({
      "PUT /user_amy/role": () => response({ detail: "'user_amy' has a deleted identity and cannot be granted a role" }, 409),
    }));
    mount();

    await userEvent.setup().click(await screen.findByRole("button", { name: "Make dev" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("has a deleted identity");
  });

  it("sends an invitation by email and lists it as pending", async () => {
    let invited = false;
    const fetchMock = serve(base({
      "GET /invitations": () => response(invited ? [PENDING] : []),
      "POST /invitations": () => { invited = true; return response(PENDING, 201); },
    }));
    mount();
    const user = userEvent.setup();

    await user.type(await screen.findByRole("textbox", { name: "Email" }), "friend@example.com");
    await user.click(screen.getByRole("button", { name: "Invite" }));

    const post = fetchMock.mock.calls.find(([url, init]) => init?.method === "POST" && url.endsWith("/invitations"))!;
    expect(post[1]?.body).toBe(JSON.stringify({ email: "friend@example.com" }));
    expect(await screen.findByText("Invitation sent to friend@example.com.")).toBeInTheDocument();
    const pending = await screen.findByRole("list", { name: "Pending invitations" });
    expect(within(pending).getByText("friend@example.com")).toBeInTheDocument();
  });

  it.each(["resend", "revoke"] as const)("%ss a pending invitation through its route", async (action) => {
    const fetchMock = serve(base({
      "GET /invitations": () => response([PENDING]),
      [`POST /invitations/${PENDING.id}/${action}`]: () => response({ ...PENDING, state: action === "revoke" ? "revoked" : "pending" }),
    }));
    mount();

    const label = action === "revoke" ? "Revoke" : "Resend";
    await userEvent.setup().click(await screen.findByRole("button", { name: label }));

    await vi.waitFor(() =>
      expect(fetchMock.mock.calls.some(([url]) => url === apiUrl(`/admin/people/invitations/${PENDING.id}/${action}`))).toBe(true),
    );
  });

  it("shows WorkOS's refusal of an invitation", async () => {
    serve(base({ "POST /invitations": () => response({ detail: "Email must be a valid email address." }, 400) }));
    mount();
    const user = userEvent.setup();

    await user.type(await screen.findByRole("textbox", { name: "Email" }), "a@b.c");
    await user.click(screen.getByRole("button", { name: "Invite" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Email must be a valid email address.");
  });

  it.each([
    [null, "No WorkOS application is configured"],
    [{ checked_at: minutesAgo(4), interval_seconds: 300, stale: false }, "last synced 4m ago; the sync runs every 5 minutes"],
    [{ checked_at: minutesAgo(40), interval_seconds: 300, stale: true }, "last ran 40m ago, more than three runs late"],
    [{ checked_at: null, interval_seconds: 300, stale: true }, "has never run"],
  ])("reports the deletion sync: %j", async (sync, text) => {
    serve(base({ "GET /": () => response(peopleBody(sync)) }));
    mount();

    expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
  });
});

/** Answer the people read as *mode* says; the invitations answer empty. */
function serveRead(mode: ReadMode) {
  if (mode === "pending") {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => undefined)));
    return;
  }
  let answered = false;
  serve(base({
    "GET /": () => {
      const fail = mode === "failed" || (mode === "answered-then-failed" && answered);
      answered = true;
      return fail ? response({ detail: "Server error" }, 500) : response(peopleBody());
    },
  }));
}

/** How each row of the shared mark table puts the people read in its state. */
const MARK_STATES = queryMarkStates({
  serve: serveRead,
  open,
  key: peopleKeys.all,
  url: "/settings?section=people",
  loaded: () => screen.findByRole("cell", { name: /Owner/ }),
  failed: () => screen.findByRole("alert"),
});

it("has an arrangement for every settings-people row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-people").map((row) => row.state).sort());
});

it.each(markCases("settings-people"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/settings?section=people");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
