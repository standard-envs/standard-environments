import { expect, it } from "vitest";

import type { ZeroGithubGrant, ZeroOrg } from "@/lib/zero-reads";

import { orgsFromZero } from "./orgs-hooks";

const NOW = Date.parse("2026-12-02T00:00:00Z");
const DAY = 24 * 60 * 60 * 1000;

/** A fresh Organization grant on *installation*. */
function grant(userId: string, installationId: number, accountLogin: string, verifiedAt = NOW, name: string | null = userId): ZeroGithubGrant {
  return { userId, installationId, accountLogin, accountType: "Organization", verifiedAt, user: { displayName: name } };
}

it("merges named and GitHub members into REST's fields and order", /** The page's shape matches `GET /orgs`. */ () => {
  const named: ZeroOrg[] = [{
    name: "acme", displayName: "Acme", githubLogin: "acme-inc", githubInstallationId: 7,
    members: [
      { org: "acme", userId: "alice", role: "member", user: { displayName: "Alice" } },
      { org: "acme", userId: "bob", role: "owner", user: { displayName: "Bob" } },
    ],
    githubGrants: [
      grant("carol", 7, "acme-inc", NOW, "Carol"),
      grant("dave", 7, "acme-inc", NOW - 31 * DAY, "Dave"),
      { ...grant("eve", 7, "acme-inc", NOW, "Eve"), accountType: "User" },
    ],
  }];
  const github: ZeroOrg[] = [
    { name: "gamma", displayName: "Gamma", githubInstallationId: 9, members: [], githubGrants: [grant("alice", 9, "gamma-inc", NOW, "Alice")] },
    { name: "delta", displayName: "Delta", githubInstallationId: 8, members: [], githubGrants: [grant("alice", 8, "delta-inc", NOW - 31 * DAY, "Alice")] },
  ];
  const grants = [grant("alice", 9, "gamma-inc", NOW, "Alice"), grant("alice", 8, "delta-inc", NOW - 31 * DAY, "Alice")];

  const merged = orgsFromZero({ named, github, grants, now: NOW, viewerId: "alice", viewerEmail: "me@example.test" });

  expect(merged.orgs.map(/** The org names. */ (org) => org.name)).toEqual(["acme", "gamma"]);
  expect(merged.orgs[0]).toEqual({
    name: "acme", displayName: "Acme", githubLogin: "acme-inc", role: "member",
    members: [
      { userId: "bob", displayName: "Bob", email: null, role: "owner", viaGithub: false },
      { userId: "alice", displayName: "Alice", email: "me@example.test", role: "member", viaGithub: false },
      { userId: "carol", displayName: "Carol", email: null, role: "member", viaGithub: true },
    ],
  });
  expect(merged.orgs[1]).toEqual({
    name: "gamma", displayName: "Gamma", githubLogin: null, role: "member",
    members: [{ userId: "alice", displayName: "Alice", email: "me@example.test", role: "member", viaGithub: true }],
  });
  expect(merged.githubOrganizations).toEqual(["gamma-inc"]);
});

it("orders orgs, members and logins by code unit, not the browser's locale", /** Mixed case must match the replica's order. */ () => {
  const named: ZeroOrg[] = [
    { name: "Zeta", members: [
      { org: "Zeta", userId: "Zed", role: "member", user: { displayName: "Zed" } },
      { org: "Zeta", userId: "alice", role: "owner", user: { displayName: "Alice" } },
    ] },
    { name: "alpha", members: [] },
  ];
  const grants = [grant("alice", 1, "alpha-inc"), grant("alice", 2, "Zed-inc")];

  const merged = orgsFromZero({ named, github: [], grants, now: NOW, viewerId: "alice", viewerEmail: null });

  expect(merged.orgs.map(/** The org names. */ (org) => org.name)).toEqual(["Zeta", "alpha"]);
  expect(merged.orgs[0].members.map(/** The member ids. */ (member) => member.userId)).toEqual(["alice", "Zed"]);
  expect(merged.githubOrganizations).toEqual(["Zed-inc", "alpha-inc"]);
});

it("lists an org returned by both membership queries once", /** A named member with a fresh grant keeps the named role. */ () => {
  const org: ZeroOrg = {
    name: "acme", displayName: "Acme", githubInstallationId: 7,
    members: [{ org: "acme", userId: "alice", role: "owner", user: { displayName: "Alice" } }],
    githubGrants: [grant("alice", 7, "acme-inc")],
  };
  const merged = orgsFromZero({ named: [org], github: [org], grants: [], now: NOW, viewerId: "alice", viewerEmail: null });

  expect(merged.orgs).toHaveLength(1);
  expect(merged.orgs[0].role).toBe("owner");
  expect(merged.orgs[0].members).toHaveLength(1);
});
