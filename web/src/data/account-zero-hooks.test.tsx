import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import type { ZeroApiKey, ZeroViewerProfile } from "@/lib/zero-reads";

/** The replica's answers the three hooks read, set per test. */
const replica = vi.hoisted(() => ({
  profile: undefined as ZeroViewerProfile | undefined,
  keys: [] as ZeroApiKey[] | undefined,
  prefix: "ge-sk-" as string | undefined,
}));

vi.mock("@/lib/zero-reads", () => ({
  useZeroViewerProfile: /** The row this test holds. */ () => replica.profile,
  useZeroApiKeys: /** The keys this test holds. */ () => replica.keys,
  useZeroKeyPrefix: /** The prefix the token mint answered with. */ () => replica.prefix,
}));

import { useApiKeys, useRecordGatewayCalls } from "./api-keys-hooks";
import { useProfile } from "./profile-hooks";

/** A fresh query client around each hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{children}</QueryClientProvider>;
}

const OWNER = { displayName: "Alice", email: "alice@example.test", role: "contributor" } as const;
const PROFILE: ZeroViewerProfile = { userId: "alice", firstName: "Alice", lastName: "A", githubUsername: "alice",
  linkedinUrl: null, websiteUrl: null, profileComplete: true, recordGatewayCalls: false };
const KEY: ZeroApiKey = { prefix: "abc123", userId: "alice", label: "laptop", createdAt: 1_700_000_000_000,
  lastUsedAt: null, expiresAt: null, revokedAt: null };

const profileWire = { first_name: "Alice", last_name: "A", github_username: null, linkedin_url: null, website_url: null,
  display_name: "Alice A", email: "alice@example.test", role: "contributor", profile_complete: true };

beforeEach(() => {
  replica.profile = undefined;
  replica.keys = undefined;
  replica.prefix = "ge-sk-";
  vi.unstubAllGlobals();
});

it("answers the profile from the replica row with no REST read", async () => {
  replica.profile = PROFILE;
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useProfile("alice", OWNER), { wrapper });
  await waitFor(() => expect(result.current.data?.profileComplete).toBe(true));
  expect(result.current.data).toMatchObject({ firstName: "Alice", email: "alice@example.test", role: "contributor" });
  expect(fetchMock).not.toHaveBeenCalled();
});

it("reads the profile over REST when the replica holds no row", async () => {
  const fetchMock = vi.fn(async () => Response.json(profileWire));
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useProfile("alice", OWNER), { wrapper });
  await waitFor(() => expect(result.current.data?.firstName).toBe("Alice"));
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("shows the deployment prefix on a replica key row and reads no REST list", async () => {
  replica.keys = [KEY];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useApiKeys("alice"), { wrapper });
  await waitFor(() => expect(result.current.data).toHaveLength(1));
  expect(result.current.data?.[0]).toMatchObject({ prefix: "abc123", startsWith: "ge-sk-abc123", label: "laptop" });
  expect(fetchMock).not.toHaveBeenCalled();
});

it("answers the call-record switch from the same replica profile row", async () => {
  replica.profile = PROFILE;
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useRecordGatewayCalls("alice"), { wrapper });
  await waitFor(() => expect(result.current.data).toBe(false));
  expect(fetchMock).not.toHaveBeenCalled();
});
