import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import { addPendingWrite, clearPendingWrites, pendingWrites, PENDING_WRITE_MS } from "@/lib/pending-writes";
import type { ApiKey } from "./api-keys-client";
import type { ZeroApiKey, ZeroViewerProfile } from "@/lib/zero-reads";

/** The replica's answers the three hooks read, set per test. */
const replica = vi.hoisted(() => ({
  profile: undefined as ZeroViewerProfile | undefined,
  keys: [] as ZeroApiKey[] | undefined,
  prefix: "ge-sk-" as string | undefined,
}));

vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroViewerProfile: /** The row this test holds. */ () => replica.profile,
  useZeroApiKeys: /** The keys this test holds. */ () => replica.keys,
  useZeroKeyPrefix: /** The prefix the token mint answered with. */ () => replica.prefix,
}));

import { apiKeyKeys, apiKeysWriteKey, recordSupersedes, recordWriteKey, useApiKeys, useCreateApiKey, useRecordGatewayCalls, useRevokeApiKey, useSaveRecordGatewayCalls } from "./api-keys-hooks";
import { profileKeys, profileSupersedes, profileWriteKey, useProfile, useWriteProfile } from "./profile-hooks";

/** The query client each test can write a save answer into. */
let client: QueryClient;
/** A fresh query client around each hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const OWNER = { displayName: "Alice", email: "alice@example.test", role: "contributor" } as const;
const PROFILE: ZeroViewerProfile = { userId: "alice", firstName: "Alice", lastName: "A", githubUsername: "alice",
  linkedinUrl: null, websiteUrl: null, profileComplete: true, onboardingPending: null, building: null, heardAbout: null, recordGatewayCalls: false };
const KEY: ZeroApiKey = { prefix: "abc123", userId: "alice", label: "laptop", workflowId: null, createdAt: 1_700_000_000_000,
  lastUsedAt: null, expiresAt: null, revokedAt: null };

const profileWire = { first_name: "Alice", last_name: "A", github_username: null, linkedin_url: null, website_url: null,
  display_name: "Alice A", email: "alice@example.test", role: "contributor", profile_complete: true, onboarding_pending: null, building: null, heard_about: null };

beforeEach(() => {
  clearPendingWrites();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  replica.profile = undefined;
  replica.keys = undefined;
  replica.prefix = "ge-sk-";
  vi.unstubAllGlobals();
});

it("answers the profile from the replica row with no REST read", /** The replica row is the whole read. */ async () => {
  replica.profile = { ...PROFILE, building: "Search", heardAbout: "A friend", onboardingPending: false };
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useProfile("alice", OWNER), { wrapper });
  await waitFor(() => expect(result.current.data?.profileComplete).toBe(true));
  expect(result.current.data).toMatchObject({
    firstName: "Alice", email: "alice@example.test", role: "contributor",
    building: "Search", heardAbout: "A friend", onboardingPending: false,
  });
  expect(fetchMock).not.toHaveBeenCalled();
});

it("ignores a replica change that leaves the profile fields alone", /** A toggled switch is not a newer profile. */ () => {
  const row: ZeroViewerProfile = { userId: "alice", firstName: "Ada", lastName: "Lovelace", githubUsername: "ada",
    linkedinUrl: null, websiteUrl: null, profileComplete: true, onboardingPending: null, building: null, heardAbout: null, recordGatewayCalls: false };
  expect(profileSupersedes(row, { ...row, recordGatewayCalls: true })).toBe(false);
  expect(profileSupersedes(row, { ...row, firstName: "Grace" })).toBe(true);
  expect(profileSupersedes(undefined, row)).toBe(false);
});

it("reads the profile over REST when the replica holds no row", /** No replica row falls back to REST. */ async () => {
  const fetchMock = vi.fn(async () => Response.json(profileWire));
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useProfile("alice", OWNER), { wrapper });
  await waitFor(() => expect(result.current.data?.firstName).toBe("Alice"));
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("shows the deployment prefix on a replica key row and reads no REST list", /** The token prefix decorates the replica row. */ async () => {
  replica.keys = [KEY, { ...KEY, prefix: "wf1234", label: "agent", workflowId: "11111111-1111-1111-1111-111111111111" }];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(/** Render the key list. */ () => useApiKeys("alice"), { wrapper });
  await waitFor(() => expect(result.current.data).toHaveLength(2));
  expect(result.current.data?.[0]).toMatchObject({ prefix: "abc123", startsWith: "ge-sk-abc123", label: "laptop", workflowId: null });
  expect(result.current.data?.[1]).toMatchObject({ prefix: "wf1234", startsWith: "ge-sk-wf1234", label: "agent", workflowId: "11111111-1111-1111-1111-111111111111" });
  expect(fetchMock).not.toHaveBeenCalled();
});

it("answers the call-record switch from the same replica profile row", /** The switch shares the profile row. */ async () => {
  replica.profile = PROFILE;
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useRecordGatewayCalls("alice"), { wrapper });
  await waitFor(() => expect(result.current.data).toBe(false));
  expect(fetchMock).not.toHaveBeenCalled();
});

it("shows a profile save's answer until the replica row catches up", /** The write answer precedes its replica row. */ async () => {
  replica.profile = PROFILE;
  const fetchMock = vi.fn(async () => Response.json({ ...profileWire, first_name: "Saved" }));
  vi.stubGlobal("fetch", fetchMock);
  const read = renderHook(() => useProfile("alice", OWNER), { wrapper });
  const write = renderHook(() => useWriteProfile("alice"), { wrapper });
  await waitFor(() => expect(read.result.current.data?.firstName).toBe("Alice"));
  write.result.current.mutate({ firstName: "Saved", lastName: "A", githubUsername: "", linkedinUrl: "", websiteUrl: "" });
  await waitFor(() => expect(read.result.current.data?.firstName).toBe("Saved"));
  replica.profile = { ...PROFILE, firstName: "Saved", githubUsername: null };
  read.rerender();
  await waitFor(() => expect(pendingWrites(profileWriteKey("alice"))).toHaveLength(0));
  expect(read.result.current.data?.firstName).toBe("Saved");
});

it("shows a created key until the replica catches up, and keeps the replica's prefix", /** A created key joins the replica list once. */ async () => {
  replica.keys = [KEY];
  const fetchMock = vi.fn(async () => Response.json({
    key: "ge-sk-new.secret",
    api_key: { prefix: "newkey", starts_with: "ge-sk-newkey", label: "new", created_at: "2026-12-01T00:00:00Z", last_used_at: null, expires_at: null, revoked_at: null, reaches_models: false },
    reaches_models: false,
    gateway_base_url: null,
  }));
  vi.stubGlobal("fetch", fetchMock);
  const result = renderHook(() => useApiKeys("alice"), { wrapper });
  const create = renderHook(() => useCreateApiKey("alice"), { wrapper });
  await waitFor(() => expect(result.result.current.data).toHaveLength(1));
  create.result.current.mutate({ label: "new", expiresInDays: 90 });
  await waitFor(() => expect(result.result.current.data?.[0]?.prefix).toBe("newkey"));
  expect(result.result.current.data?.[1]?.prefix).toBe("abc123");
});

it("shows a saved call-record switch until the replica row catches up", /** The saved switch precedes its replica row. */ async () => {
  replica.profile = PROFILE;
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ record: true })));
  const read = renderHook(() => useRecordGatewayCalls("alice"), { wrapper });
  const write = renderHook(() => useSaveRecordGatewayCalls("alice"), { wrapper });
  await waitFor(() => expect(read.result.current.data).toBe(false));
  write.result.current.mutate(true);
  await waitFor(() => expect(read.result.current.data).toBe(true));
  replica.profile = { ...PROFILE, recordGatewayCalls: true };
  read.rerender();
  await waitFor(() => expect(pendingWrites(recordWriteKey("alice"))).toHaveLength(0));
  expect(read.result.current.data).toBe(true);
});

it("asks REST again when a profile save outlives its one shot", /** A cached save answer is not a current read. */ async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  replica.profile = PROFILE;
  client.setDefaultOptions({ queries: { retry: false, staleTime: Infinity } });
  client.setQueryData(profileKeys.own("alice"), { firstName: "Saved", lastName: "A", githubUsername: null,
    linkedinUrl: null, websiteUrl: null, displayName: "Alice A", email: "alice@example.test", role: "contributor", profileComplete: true });
  const fetchMock = vi.fn(async () => Response.json(profileWire));
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(/** Render the profile. */ () => useProfile("alice", OWNER), { wrapper });
  act(/** Start a save the replica never shows. */ () => addPendingWrite(profileWriteKey("alice"), {
    apply: /** Keep the saved profile. */ () => ({ ...result.current.data!, firstName: "Saved" }),
    matches: /** Never matches in this test. */ () => false,
  }));
  await waitFor(() => expect(result.current.data?.firstName).toBe("Saved"));
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  await waitFor(() => expect(fetchMock).toHaveBeenCalled());
  await waitFor(/** Wait for the read profile over the cached save. */ () => expect(result.current.data?.firstName).toBe("Alice"));
  vi.useRealTimers();
});

it("asks REST again when a call-record save outlives its one shot", /** A cached switch answer is not a current read. */ async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  replica.profile = PROFILE;
  client.setDefaultOptions({ queries: { retry: false, staleTime: Infinity } });
  client.setQueryData(apiKeyKeys.recordCalls("alice"), true);
  const fetchMock = vi.fn(async () => Response.json({ record: false }));
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(/** Render the call-record switch. */ () => useRecordGatewayCalls("alice"), { wrapper });
  act(/** Start a save the replica never shows. */ () => addPendingWrite(recordWriteKey("alice"), {
    apply: /** Keep the saved switch. */ () => true,
    matches: /** Never matches in this test. */ () => false,
  }));
  await waitFor(() => expect(result.current.data).toBe(true));
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  await waitFor(() => expect(fetchMock).toHaveBeenCalled());
  await waitFor(/** Wait for the read switch over the cached save. */ () => expect(result.current.data).toBe(false));
  vi.useRealTimers();
});

it("ignores a profile change that leaves the call-record switch alone", /** A name change is not a newer switch. */ () => {
  expect(recordSupersedes(PROFILE, { ...PROFILE, firstName: "Alice B" })).toBe(false);
  expect(recordSupersedes(PROFILE, { ...PROFILE, recordGatewayCalls: true })).toBe(true);
});

it("keeps the saved call-record switch over an unrelated profile change", /** Only a switch change ends the fallback. */ async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  replica.profile = PROFILE;
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => Response.json({ record: init?.method === "PUT" }));
  vi.stubGlobal("fetch", fetchMock);
  const read = renderHook(/** Render the call-record switch. */ () => useRecordGatewayCalls("alice"), { wrapper });
  const write = renderHook(/** Save the call-record switch. */ () => useSaveRecordGatewayCalls("alice"), { wrapper });
  await waitFor(() => expect(read.result.current.data).toBe(false));
  write.result.current.mutate(true);
  await waitFor(() => expect(read.result.current.data).toBe(true));
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  replica.profile = { ...PROFILE, firstName: "Alice B" };
  read.rerender();
  expect(read.result.current.data).toBe(true);
  vi.useRealTimers();
});

it("does not hide the replica's other keys when a create seeds no REST cache", /** A create adds to the rows shown. */ async () => {
  replica.keys = [KEY];
  const fetchMock = vi.fn(async () => Response.json({
    key: "ge-sk-new.secret",
    api_key: { prefix: "newkey", starts_with: "ge-sk-newkey", label: "new", created_at: "2026-12-01T00:00:00Z", last_used_at: null, expires_at: null, revoked_at: null, reaches_models: false },
    reaches_models: false,
    gateway_base_url: null,
  }));
  vi.stubGlobal("fetch", fetchMock);
  const keys = renderHook(() => useApiKeys("alice"), { wrapper });
  const create = renderHook(({ current }) => useCreateApiKey("alice", current), {
    wrapper,
    initialProps: { current: undefined as ReturnType<typeof useApiKeys>["data"] },
  });
  await waitFor(() => expect(keys.result.current.data).toHaveLength(1));
  create.rerender({ current: keys.result.current.data });
  create.result.current.mutate({ label: "new", expiresInDays: 90 });
  await waitFor(() => expect(create.result.current.isSuccess).toBe(true));
  expect(keys.result.current.data?.map(/** The listed prefix. */ (key) => key.prefix)).toEqual(["newkey", "abc123"]);
});

it("keeps a key hidden when its create reaches the replica after its revoke", /** The later revoke wins over the create. */ async () => {
  replica.keys = [KEY];
  const created = { prefix: "newkey", userId: "alice", label: "new", workflowId: null, createdAt: 1_700_000_000_000,
    lastUsedAt: null, expiresAt: null, revokedAt: null };
  const fetchMock = vi.fn(/** Answer the create or revoke call. */ async (_url: string, init?: RequestInit) => init?.method === "DELETE"
    ? new Response(null, { status: 204 })
    : Response.json({
        key: "ge-sk-new.secret",
        api_key: { prefix: "newkey", starts_with: "ge-sk-newkey", label: "new", created_at: "2026-12-01T00:00:00Z", last_used_at: null, expires_at: null, revoked_at: null, reaches_models: false },
        reaches_models: false,
        gateway_base_url: null,
      }));
  vi.stubGlobal("fetch", fetchMock);
  const list = renderHook(() => useApiKeys("alice"), { wrapper });
  const create = renderHook(() => useCreateApiKey("alice"), { wrapper });
  const revoke = renderHook(() => useRevokeApiKey("alice"), { wrapper });
  await waitFor(() => expect(list.result.current.data).toHaveLength(1));
  create.result.current.mutate({ label: "new", expiresInDays: 90 });
  await waitFor(() => expect(create.result.current.isSuccess).toBe(true));
  revoke.result.current.mutate("newkey");
  await waitFor(() => expect(revoke.result.current.isSuccess).toBe(true));
  const remaining = pendingWrites<ApiKey[] | undefined>(apiKeysWriteKey("alice"));
  expect(remaining).toHaveLength(1);
  expect(remaining[0].apply([{ prefix: "abc123" } as ApiKey, { prefix: "newkey" } as ApiKey])).toEqual([{ prefix: "abc123" }]);
  replica.keys = [KEY, created];
  list.rerender();
  await waitFor(() => expect(list.result.current.data?.map(/** The listed prefix. */ (key) => key.prefix)).toEqual(["abc123"]));
  replica.keys = [KEY, { ...created, revokedAt: 1_700_000_100_000 }];
  list.rerender();
  await waitFor(() => expect(list.result.current.data?.find(/** The revoked row. */ (key) => key.prefix === "newkey")?.revokedAt).toBe(new Date(1_700_000_100_000).toISOString()));
});

it("asks REST after a key write outlives its one shot", /** Expiry falls back to a fresh read. */ async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  replica.keys = [KEY];
  const fetchMock = vi.fn(async () => Response.json([]));
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(/** Render the key list. */ () => useApiKeys("alice"), { wrapper });
  await waitFor(() => expect(result.current.data).toHaveLength(1));
  act(/** Start a write the replica never shows. */ () => addPendingWrite(apiKeysWriteKey("alice"), {
    apply: /** Keep the rows. */ (rows) => rows,
    matches: /** Never matches in this test. */ () => false,
  }));
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  await waitFor(() => expect(fetchMock).toHaveBeenCalled());
  await waitFor(/** Wait for the read key list over the written rows. */ () => expect(result.current.data).toEqual([]));
  vi.useRealTimers();
});
