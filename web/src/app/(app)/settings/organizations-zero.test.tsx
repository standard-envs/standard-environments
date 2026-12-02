import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";
import { PENDING_WRITE_MS } from "@/lib/pending-writes";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroGithubGrant, ZeroOrg } from "@/lib/zero-reads";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";

import { Organizations } from "./organizations";

/** The replica's org answers this test holds, set per case. */
const replica = vi.hoisted(/** The replica's org answers this test holds, set per case. */ () => ({
  named: [] as ZeroOrg[] | typeof ZERO_PENDING | undefined,
  github: [] as ZeroOrg[],
  grants: [] as ZeroGithubGrant[],
}));

vi.mock("@/lib/zero-reads", /** Mock the three org reads beside the real module. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroNamedOrgs: /** The named-member orgs this test holds. */ () => replica.named,
  useZeroGithubOrgs: /** The GitHub-only orgs this test holds. */ () => replica.github,
  useZeroGithubOrganizations: /** The fresh grants this test holds. */ () => replica.grants,
}));

/** A fetch stub that fails the test if the page reads over REST. */
function noFetch() {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** A fetch response stub with the given JSON body. */
function response(payload: unknown): Response {
  return { ok: true, status: 200, json: /** The response body. */ async () => payload } as Response;
}

/** The verified session every case renders under, with an email only the viewer may see. */
const IDENTITY = { ...identityStore.PRESETS.contributor, email: "me@example.test" };

/** The section under *client*. */
function page(client: QueryClient) {
  return (
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={IDENTITY}><Organizations /></IdentityProvider>
    </QueryClientProvider>
  );
}

/** The section in a fresh query client with retries off. */
function open() {
  return page(new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } }));
}

const NOW = Date.now();
const DAY = 24 * 60 * 60 * 1000;

/** A fresh Organization grant on *installation*. */
function grant(userId: string, installationId: number, accountLogin: string, verifiedAt = NOW, name: string | null = userId): ZeroGithubGrant {
  return { userId, installationId, accountLogin, accountType: "Organization", verifiedAt, user: { displayName: name } };
}

const ALICE = IDENTITY.userId;

/** One org as the REST list and the organization mutations return it. */
function wireOrg(members: string[], githubLogin: string | null = null) {
  return {
    name: "acme", display_name: "Acme", github_login: githubLogin, role: "owner",
    members: members.map(/** One member of the wire org. */ (id) => ({
      user_id: id, display_name: id === ALICE ? "Alice" : `${id[0].toUpperCase()}${id.slice(1)}`,
      email: id === ALICE ? "me@example.test" : null, role: id === ALICE ? "owner" : "member", via_github: false,
    })),
  };
}

beforeEach(/** Start each case with no replica answers. */ () => {
  replica.named = [];
  replica.github = [];
  replica.grants = [];
});

afterEach(/** Restore real time and globals. */ () => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("renders named and GitHub-only orgs from the replica with no REST read", /** Both membership paths answer over Zero. */ () => {
  const fetchMock = noFetch();
  replica.named = [{
    name: "acme", displayName: "Acme", githubLogin: "acme-inc", githubInstallationId: 7,
    members: [
      { org: "acme", userId: ALICE, role: "owner", user: { displayName: "Alice" } },
      { org: "acme", userId: "bob", role: "member", user: { displayName: "Bob" } },
    ],
    githubGrants: [grant("carol", 7, "acme-inc", NOW, "Carol")],
  }];
  replica.github = [{
    name: "gamma", displayName: "Gamma", githubInstallationId: 9, members: [],
    githubGrants: [grant(ALICE, 9, "gamma-inc", NOW, "Alice")],
  }];
  replica.grants = [grant(ALICE, 9, "gamma-inc", NOW, "Alice"), grant("dave", 7, "acme-inc", NOW - 31 * DAY, "Dave")];

  render(open());

  const acme = screen.getByRole("article", { name: "Org acme" });
  expect(within(acme).getByText("Carol")).toBeInTheDocument();
  expect(within(acme).getByText("member through GitHub")).toBeInTheDocument();
  expect(within(acme).getByText("me@example.test")).toBeInTheDocument();
  expect(screen.getByRole("article", { name: "Org gamma" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Create org from gamma-inc" })).toBeInTheDocument();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("shows a member added to the replica without a REST read", /** A membership change arrives live. */ () => {
  const fetchMock = noFetch();
  replica.named = [{
    name: "acme", displayName: "Acme", githubInstallationId: null,
    members: [{ org: "acme", userId: ALICE, role: "owner", user: { displayName: "Alice" } }],
  }];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const { rerender } = render(page(client));

  act(/** A live membership change. */ () => {
    replica.named = [{
      name: "acme", displayName: "Acme", githubInstallationId: null,
      members: [
        { org: "acme", userId: ALICE, role: "owner", user: { displayName: "Alice" } },
        { org: "acme", userId: "dave", role: "member", user: { displayName: "Dave" } },
      ],
    }];
  });
  rerender(page(client));

  expect(screen.getByText("Dave")).toBeInTheDocument();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("waits for a starting replica, then reads REST when it cannot answer", /** The pending gate prevents a double read. */ async () => {
  const fetchMock = vi.fn().mockResolvedValue(response({ orgs: [], github_organizations: [] }));
  vi.stubGlobal("fetch", fetchMock);
  replica.named = ZERO_PENDING;
  replica.github = [];
  replica.grants = [];
  const { rerender } = render(open());

  expect(fetchMock).not.toHaveBeenCalled();
  replica.named = undefined;
  rerender(open());
  await waitFor(/** The REST fallback read. */ () => expect(fetchMock).toHaveBeenCalledTimes(1));
  expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/orgs"));
});

it("shows a change saved over REST while the replica still shows the old list", /** A write's answer outlives a lagging replica. */ async () => {
  const fetchMock = vi.fn().mockResolvedValue(response({
    name: "acme", display_name: "Acme", github_login: null, role: "owner",
    members: [
      { user_id: ALICE, display_name: "Alice", email: "me@example.test", role: "owner", via_github: false },
      { user_id: "dave", display_name: "Dave", email: null, role: "member", via_github: false },
    ],
  }));
  vi.stubGlobal("fetch", fetchMock);
  replica.named = [{
    name: "acme", displayName: "Acme", githubInstallationId: null,
    members: [{ org: "acme", userId: ALICE, role: "owner", user: { displayName: "Alice" } }],
  }];
  const user = userEvent.setup();
  render(open());

  const card = screen.getByRole("article", { name: "Org acme" });
  await user.type(within(card).getByLabelText("Add a member by email"), "dave@example.test");
  await user.click(within(card).getByRole("button", { name: "Add member" }));

  expect(await screen.findByText("Dave")).toBeInTheDocument();
  expect(fetchMock.mock.calls.every(/** Only the write went out, no list read. */ ([url]) => url === apiUrl("/orgs/acme/members"))).toBe(true);
});

it("drops a GitHub member and a GitHub-only org at the grant's 30-day deadline", /** REST's read-time freshness check becomes a one-shot wait. */ () => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  const fetchMock = noFetch();
  const expiringMember = grant("carol", 7, "acme-inc", NOW - 30 * DAY + 1_000, "Carol");
  const expiringOrg = grant(ALICE, 9, "gamma-inc", NOW - 30 * DAY + 1_000, "Alice");
  replica.named = [{
    name: "acme", displayName: "Acme", githubInstallationId: 7,
    members: [{ org: "acme", userId: ALICE, role: "owner", user: { displayName: "Alice" } }],
    githubGrants: [expiringMember],
  }];
  replica.github = [{ name: "gamma", displayName: "Gamma", githubInstallationId: 9, members: [], githubGrants: [expiringOrg] }];
  replica.grants = [expiringMember, expiringOrg];

  render(open());

  expect(screen.getByText("Carol")).toBeInTheDocument();
  expect(screen.getByRole("article", { name: "Org gamma" })).toBeInTheDocument();
  act(/** Advance past the grant's deadline. */ () => { vi.advanceTimersByTime(1_001); });
  expect(screen.queryByText("Carol")).not.toBeInTheDocument();
  expect(screen.queryByRole("article", { name: "Org gamma" })).not.toBeInTheDocument();
  expect(screen.getByRole("article", { name: "Org acme" })).toBeInTheDocument();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("keeps the newer answer when two org changes resolve out of order", /** A late older response cannot replace a newer one. */ async () => {
  replica.named = [{
    name: "acme", displayName: "Acme", githubInstallationId: 7,
    members: [{ org: "acme", userId: ALICE, role: "owner", user: { displayName: "Alice" } }],
  }];
  replica.grants = [grant(ALICE, 7, "acme-inc")];
  let resolveAdd!: (value: Response) => void;
  let resolveLink!: (value: Response) => void;
  const fetchMock = vi.fn(/** Hold the add or link answer by its URL. */ (url: string) => url === apiUrl("/orgs/acme/members")
    ? new Promise<Response>(/** Hold the add's answer. */ (resolve) => { resolveAdd = resolve; })
    : new Promise<Response>(/** Hold the link's answer. */ (resolve) => { resolveLink = resolve; }));
  vi.stubGlobal("fetch", fetchMock);
  render(open());

  const card = screen.getByRole("article", { name: "Org acme" });
  fireEvent.change(within(card).getByLabelText("Add a member by email"), { target: { value: "dave@example.test" } });
  fireEvent.click(within(card).getByRole("button", { name: "Add member" }));
  await waitFor(/** The add request is in flight. */ () => expect(fetchMock).toHaveBeenCalledTimes(1));
  fireEvent.change(within(card).getByLabelText("GitHub organization for acme"), { target: { value: "acme-inc" } });
  await waitFor(/** The link request is in flight. */ () => expect(fetchMock).toHaveBeenCalledTimes(2));
  expect(fetchMock.mock.calls.map(/** The two writes' URLs. */ ([url]) => url)).toEqual([
    apiUrl("/orgs/acme/members"), apiUrl("/orgs/acme/github"),
  ]);

  await act(/** Resolve the newer link answer first. */ async () => { resolveLink(response(wireOrg([ALICE], "acme-inc"))); });
  await act(/** Then the older add answer. */ async () => { resolveAdd(response(wireOrg([ALICE, "dave"]))); });

  const linked = screen.getByRole("article", { name: "Org acme" });
  expect(within(linked).getByText("linked to GitHub acme-inc")).toBeInTheDocument();
  expect(within(linked).queryByText("Dave")).not.toBeInTheDocument();
});

it("keeps the replica rows while an expired write's REST refetch is in flight", /** A cached REST list is not newer than the replica. */ async () => {
  const stale = response({ orgs: [wireOrg([ALICE])], github_organizations: [] });
  const waiting = new Promise<Response>(/** Hold the list refetch open. */ () => {});
  let reads = 0;
  const fetchMock = vi.fn(/** Answer the write and the two list reads. */ (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") return Promise.resolve(/** The saved org answer. */ response(wireOrg([ALICE, "dave", "erin"])));
    reads += 1;
    return reads === 1 ? Promise.resolve(/** The first list read. */ stale) : /** The refetch held open. */ waiting;
  });
  vi.stubGlobal("fetch", fetchMock);
  replica.named = undefined;
  replica.github = [];
  replica.grants = [];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const { rerender } = render(page(client));
  expect(await screen.findByText("Alice")).toBeInTheDocument();

  replica.named = [{
    name: "acme", displayName: "Acme", githubInstallationId: null,
    members: [
      { org: "acme", userId: ALICE, role: "owner", user: { displayName: "Alice" } },
      { org: "acme", userId: "dave", role: "member", user: { displayName: "Dave" } },
    ],
  }];
  rerender(page(client));
  expect(screen.getByText("Dave")).toBeInTheDocument();

  vi.useFakeTimers();
  const card = screen.getByRole("article", { name: "Org acme" });
  fireEvent.change(within(card).getByLabelText("Add a member by email"), { target: { value: "erin@example.test" } });
  fireEvent.click(within(card).getByRole("button", { name: "Add member" }));
  await act(/** Let the write settle. */ async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getByText("Erin")).toBeInTheDocument();

  await act(/** Pass the write's one shot. */ async () => { await vi.advanceTimersByTimeAsync(PENDING_WRITE_MS); });
  expect(screen.getByText("Dave")).toBeInTheDocument();
  expect(screen.queryByText("Erin")).not.toBeInTheDocument();
  expect(reads).toBe(2);
});
