import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { ZeroPersonAccount, ZeroPersonInvitation, ZeroPeopleState } from "@/lib/zero-reads";

/** The replica answers the People hooks read, set per test. */
const replica = vi.hoisted(() => ({
  accounts: undefined as ZeroPersonAccount[] | undefined,
  invitations: undefined as ZeroPersonInvitation[] | undefined,
  state: undefined as ZeroPeopleState[] | undefined,
}));

vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPeopleAccounts: () => replica.accounts,
  useZeroPeopleInvitations: () => replica.invitations,
  useZeroPeopleState: () => replica.state,
}));

import { clearPendingWrites, pendingWrites } from "@/lib/pending-writes";

import { INVITE_WRITES, useChangeInvitation, useInvitations, usePeople, useSetPersonRole } from "./people-hooks";

const NOW = Date.parse("2026-12-02T00:00:00Z");

const ACCOUNT: ZeroPersonAccount = {
  userId: "user_owner", displayName: "Owner", email: "owner@example.com", githubUsername: null,
  linkedinUrl: null, websiteUrl: null, role: "admin", isActive: true, createdAt: NOW, hasIdentity: true,
  ownerKey: "audience:owner",
};
const INVITE: ZeroPersonInvitation = {
  invitationId: "invitation_01TEST", email: "friend@example.com", state: "pending",
  expiresAt: NOW, createdAt: NOW, ownerKey: "audience:owner",
};
/** A directory state row. `checkedAt` is when the sync last ran. */
function state(checkedAt: number): ZeroPeopleState {
  return {
    stateId: "directory", checkedAt, intervalSeconds: 10, configured: true, invitationsAt: checkedAt,
    ownerKey: "audience:owner",
  };
}

/** A fresh query client for one People hook render. */
function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  replica.accounts = undefined;
  replica.invitations = undefined;
  replica.state = undefined;
  vi.unstubAllGlobals();
});

afterEach(() => {
  clearPendingWrites();
  vi.useRealTimers();
});

it("shows the owner's accounts, invitations and deletion sync without a REST read", () => {
  replica.accounts = [ACCOUNT];
  replica.invitations = [INVITE];
  replica.state = [state(Date.now())];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const people = renderHook(() => usePeople(), { wrapper });
  const invitations = renderHook(() => useInvitations(), { wrapper });
  expect(people.result.current.data?.people[0]?.email).toBe("owner@example.com");
  expect(people.result.current.data?.deletionSync?.stale).toBe(false);
  expect(invitations.result.current.data?.[0]?.email).toBe("friend@example.com");
  expect(fetchMock).not.toHaveBeenCalled();
});

it("refuses a replica with no owner rows and does not call REST", () => {
  replica.accounts = [];
  replica.invitations = [];
  replica.state = [];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const people = renderHook(() => usePeople(), { wrapper });
  const invitations = renderHook(() => useInvitations(), { wrapper });
  expect(people.result.current.data?.people).toEqual([]);
  expect(invitations.result.current.data).toEqual([]);
  expect(fetchMock).not.toHaveBeenCalled();
});

it("flips a fresh deletion sync stale once, at three intervals", () => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  replica.accounts = [ACCOUNT];
  replica.state = [state(NOW)];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => usePeople(), { wrapper });
  expect(result.current.data?.deletionSync?.stale).toBe(false);
  act(() => { vi.advanceTimersByTime(30_000); });
  expect(result.current.data?.deletionSync?.stale).toBe(true);
  expect(fetchMock).not.toHaveBeenCalled();
});

it("keeps a REST deletion sync that is already stale", async () => {
  const checkedAt = new Date().toISOString();
  const fetchMock = vi.fn(async () =>
    Response.json({
      people: [],
      deletion_sync: { checked_at: checkedAt, interval_seconds: 300, stale: true },
    }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => usePeople(), { wrapper });
  await waitFor(() => expect(result.current.data?.deletionSync?.stale).toBe(true));
  expect(result.current.data?.deletionSync?.checkedAt).toBe(checkedAt);
});

it("keeps a role change on the held replica until the replica shows it", async () => {
  replica.accounts = [{ ...ACCOUNT, userId: "user_dev", role: "contributor" }];
  replica.state = [state(Date.now())];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    expect(init?.method).toBe("PUT");
    return Response.json({
      user_id: "user_dev", display_name: "Owner", email: "owner@example.com",
      github_username: null, linkedin_url: null, website_url: null,
      role: "dev", is_active: true, created_at: new Date(NOW).toISOString(), has_identity: true,
    });
  }));
  const { result } = renderHook(() => ({ people: usePeople(), role: useSetPersonRole() }), { wrapper });
  expect(result.current.people.data?.people[0]?.role).toBe("contributor");
  await act(async () => {
    await result.current.role.mutateAsync({ userId: "user_dev", role: "dev" });
  });
  expect(result.current.people.data?.people[0]?.role).toBe("dev");
});

it("drops a revoked invitation from the held replica", async () => {
  replica.accounts = [ACCOUNT];
  replica.invitations = [INVITE];
  replica.state = [state(Date.now())];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    expect(init?.method).toBe("POST");
    return Response.json({
      id: INVITE.invitationId, email: INVITE.email, state: "revoked",
      expires_at: new Date(NOW).toISOString(), created_at: new Date(NOW).toISOString(),
    });
  }));
  const { result, rerender } = renderHook(
    () => ({ invitations: useInvitations(), change: useChangeInvitation() }),
    { wrapper },
  );
  expect(result.current.invitations.data?.[0]?.email).toBe("friend@example.com");
  await act(async () => {
    await result.current.change.mutateAsync({ id: INVITE.invitationId, action: "revoke" });
  });
  expect(result.current.invitations.data).toEqual([]);
  replica.invitations = [];
  rerender();
  await waitFor(() => expect(pendingWrites(INVITE_WRITES)).toEqual([]));
});

it("reads REST when the replica has no answer", async () => {
  const fetchMock = vi.fn(async (url: string) => Response.json(url.endsWith("/invitations") ? [] : {
    people: [], deletion_sync: null,
  }));
  vi.stubGlobal("fetch", fetchMock);
  const people = renderHook(() => usePeople(), { wrapper });
  const invitations = renderHook(() => useInvitations(), { wrapper });
  await waitFor(() => expect(people.result.current.data?.people).toEqual([]));
  await waitFor(() => expect(invitations.result.current.data).toEqual([]));
  expect(fetchMock).toHaveBeenCalled();
});
