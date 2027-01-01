import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { orgKeys } from "@/data/orgs-hooks";
import { apiUrl } from "@/data/test-support";
import * as identityStore from "@/lib/identity-store";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { queryMarkStates, type ReadMode } from "@/test/query-mark-states";

import { TaskOrgs } from "./task-orgs";

/** A fetch response stub with the given JSON body and status. */
function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
}

const ME = identityStore.PRESETS.contributor.userId;

/** `OrgRead` as `routers/orgs.py` returns it, owned by the signed-in user. */
function org(overrides: Record<string, unknown> = {}) {
  return {
    name: "general-environments",
    display_name: "Standard Environments",
    github_login: null,
    role: "owner",
    members: [{ user_id: ME, display_name: "Me", email: "me@example.com", role: "owner", via_github: false }],
    ...overrides,
  };
}

/** The section in a fresh query client with retries off, ready to render. */
function open() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return { ui: <QueryClientProvider client={client}><TaskOrgs /></QueryClientProvider>, client };
}

/** Renders the section in a fresh query client with retries off. */
function mount() {
  render(open().ui);
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("TaskOrgs", () => {
  it("keeps a single organization in a capped column even when the row has room", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ orgs: [org()], github_organizations: [] })));
    mount();

    const tile = await screen.findByRole("article", { name: "Org general-environments" });
    expect(tile).toHaveClass("max-w-[28rem]");
    expect(tile.parentElement).toHaveClass("grid", "grid-cols-[repeat(auto-fill,minmax(min(100%,20rem),1fr))]");
  });

  it("creates an org from its name and display name", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ orgs: [], github_organizations: [] }))
      .mockResolvedValueOnce(response(org(), 201))
      .mockResolvedValueOnce(response({ orgs: [org()], github_organizations: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    expect(await screen.findByText(/You belong to no orgs yet/)).toBeInTheDocument();
    expect(screen.getByText(/publishing a new task under another org's name.*new versions of an existing task in an older unclaimed org still work/i)).toBeInTheDocument();
    expect(screen.queryByText(/Publishing your first task under an unused org/)).toBeNull();
    expect(screen.queryByText(/first person to publish under an unused org/i)).toBeNull();
    expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/orgs"));
    await user.type(screen.getByPlaceholderText("standard-environments"), "general-environments");
    await user.type(screen.getByPlaceholderText("Standard Environments"), "Standard Environments");
    await user.click(screen.getByRole("button", { name: "Create org" }));

    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      name: "general-environments",
      display_name: "Standard Environments",
    });
    expect(await screen.findByRole("article", { name: "Org general-environments" })).toBeInTheDocument();
  });

  it("refuses a name authoring would reject before asking the API", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ orgs: [], github_organizations: [] })));
    const user = userEvent.setup();
    mount();

    const field = await screen.findByPlaceholderText("standard-environments");
    for (const bad of ["Standard Environments", "acme!", "bad..org"]) {
      await user.clear(field);
      await user.type(field, bad);
      expect(screen.getByRole("button", { name: "Create org" })).toBeDisabled();
    }
  });

  it("lets an owner add a member by email and shows the API's refusal", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ orgs: [org()], github_organizations: [] }))
      .mockResolvedValueOnce(response({ detail: "nobody has signed in with x@example.com" }, 409));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    const card = await screen.findByRole("article", { name: "Org general-environments" });
    await user.type(within(card).getByLabelText("Add a member by email"), "x@example.com");
    await user.click(within(card).getByRole("button", { name: "Add member" }));

    expect(fetchMock.mock.calls[1][0]).toBe(apiUrl("/orgs/general-environments/members"));
    expect(await screen.findByRole("alert")).toHaveTextContent("nobody has signed in with x@example.com");
  });

  it("shows a member no controls, and marks members who belong through GitHub", async () => {
    const theirs = org({
      role: "member",
      github_login: "acme-inc",
      members: [
        { user_id: "boss", display_name: "Boss", email: null, role: "owner", via_github: false },
        { user_id: ME, display_name: "Me", email: null, role: "member", via_github: true },
      ],
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ orgs: [theirs], github_organizations: [] })));
    mount();

    const card = await screen.findByRole("article", { name: "Org general-environments" });

    expect(within(card).getByText("member through GitHub")).toBeInTheDocument();
    expect(within(card).getByText("linked to GitHub acme-inc")).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Add member" })).toBeNull();
    expect(within(card).queryByRole("button", { name: /Remove/ })).toBeNull();
  });

  it("labels a member with no saved name Unnamed, never by their account id", async () => {
    const mine = org({
      members: [
        { user_id: ME, display_name: "Me", email: null, role: "owner", via_github: false },
        { user_id: "user_01HXYZOPAQUE", display_name: null, email: null, role: "member", via_github: false },
      ],
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ orgs: [mine], github_organizations: [] })));
    mount();

    const card = await screen.findByRole("article", { name: "Org general-environments" });

    expect(within(card).getByText("Unnamed")).toBeInTheDocument();
    expect(within(card).queryByText(/user_01HXYZOPAQUE/)).toBeNull();
    const remove = within(card).getByRole("button", { name: "Remove Unnamed from general-environments" });
    expect(remove).toBeInTheDocument();
    expect(remove).toHaveClass("bg-danger");
  });

  it("creates and links an org from a connected GitHub organization", async () => {
    const created = org({ name: "acme-inc", display_name: "Acme-Inc" });
    let claimed = false;
    const fetchMock = vi.fn(/** Answer the create, the link and the list reads. */ async (_url: string, init?: RequestInit) => {
      if (init?.method === "POST") { claimed = true; return response(created, 201); }
      if (init?.method === "PUT") return response({ ...created, github_login: "Acme-Inc" });
      return response({
        orgs: claimed ? [{ ...created, github_login: "Acme-Inc" }] : [],
        github_organizations: ["Acme-Inc"],
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.click(await screen.findByRole("button", { name: "Create org from Acme-Inc" }));

    expect(await screen.findByText("linked to GitHub Acme-Inc")).toBeInTheDocument();
    const calls = fetchMock.mock.calls.map(([url, init]) => [url, (init as RequestInit | undefined)?.method]);
    expect(calls).toContainEqual([apiUrl("/orgs"), "POST"]);
    expect(calls).toContainEqual([apiUrl("/orgs/acme-inc/github"), "PUT"]);
  });

  it("clears a refusal once the user edits the field it was about", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(response({ orgs: [org()], github_organizations: [] }))
        .mockResolvedValueOnce(response({ detail: "nobody has signed in with x@example.com" }, 409)),
    );
    const user = userEvent.setup();
    mount();

    const card = await screen.findByRole("article", { name: "Org general-environments" });
    const field = within(card).getByLabelText("Add a member by email");
    await user.type(field, "x@example.com");
    await user.click(within(card).getByRole("button", { name: "Add member" }));
    await screen.findByRole("alert");
    await user.type(field, "m");

    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("drops the create button once the org exists, so a failed link is fixed from the card", async () => {
    const created = org({ name: "acme-inc", display_name: "Acme-Inc" });
    let claimed = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.method === "POST") {
          claimed = true;
          return response(created, 201);
        }
        if (init?.method === "PUT") return response({ detail: "connect GitHub first" }, 409);
        return response({ orgs: claimed ? [created] : [], github_organizations: ["Acme-Inc"] });
      }),
    );
    const user = userEvent.setup();
    mount();

    await user.click(await screen.findByRole("button", { name: "Create org from Acme-Inc" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("connect GitHub first");
    await screen.findByRole("article", { name: "Org acme-inc" });
    expect(screen.queryByRole("button", { name: "Create org from Acme-Inc" })).toBeNull();
  });
});

/** Answer the orgs read as *mode* says. */
function serve(mode: ReadMode) {
  const answered = response({ orgs: [org()], github_organizations: [] });
  const failed = response({ detail: "Server error" }, 500);
  if (mode === "pending") vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => undefined)));
  else if (mode === "answered") vi.stubGlobal("fetch", vi.fn().mockResolvedValue(answered));
  else if (mode === "failed") vi.stubGlobal("fetch", vi.fn().mockResolvedValue(failed));
  else vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(answered).mockResolvedValue(failed));
}

/** How each row of the shared mark table puts the orgs read in its state. */
const MARK_STATES = queryMarkStates({
  serve,
  open,
  key: orgKeys.own(ME),
  url: "/settings?section=task-orgs",
  loaded: () => screen.findByRole("article", { name: "Org general-environments" }),
  failed: () => screen.findByRole("alert"),
});

it("has an arrangement for every settings-task-orgs row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-task-orgs").map((row) => row.state).sort());
});

it.each(markCases("settings-task-orgs"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/settings?section=task-orgs");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
