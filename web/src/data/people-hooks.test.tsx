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

vi.mock("@/lib/zero-reads", /** Keep the real pickers and replace the three People views. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPeopleAccounts: () => replica.accounts,
  useZeroPeopleInvitations: () => replica.invitations,
  useZeroPeopleState: () => replica.state,
}));

import { clearPendingWrites, pendingWrites } from "@/lib/pending-writes";

import { INVITE_WRITES, PEOPLE_WRITES, useChangeInvitation, useInvitations, usePeople, useSendInvitation, useSetPersonRole } from "./people-hooks";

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

beforeEach(/** Clear the replica before one People hook test. */ () => {
  replica.accounts = undefined;
  replica.invitations = undefined;
  replica.state = undefined;
  vi.unstubAllGlobals();
});

afterEach(/** Drop pending writes and restore real timers. */ () => {
  clearPendingWrites();
  vi.useRealTimers();
});

it("treats a completed empty invitation list as the owner's answer", /** An empty stored list is the owner's answer. */ () => {
  replica.accounts = [ACCOUNT];
  replica.invitations = [];
  replica.state = [state(Date.now())];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useInvitations(), { wrapper });
  expect(result.current.data).toEqual([]);
  expect(result.current.isSuccess).toBe(true);
  expect(fetchMock).not.toHaveBeenCalled();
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

it("marks a configured deletion sync that has never run as stale", /** A configured directory that has never checked is stale. */ () => {
  replica.accounts = [ACCOUNT];
  replica.state = [{ ...state(NOW), checkedAt: null, invitationsAt: null }];
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => usePeople(), { wrapper });
  expect(result.current.data?.deletionSync?.checkedAt).toBeNull();
  expect(result.current.data?.deletionSync?.stale).toBe(true);
  expect(fetchMock).not.toHaveBeenCalled();
});

it("reads invitations from REST when the directory is not configured", /** An unconfigured directory does not freeze the stored list. */ async () => {
  replica.accounts = [ACCOUNT];
  replica.invitations = [INVITE];
  replica.state = [{ ...state(NOW), configured: false }];
  const fetchMock = vi.fn(async () => Response.json([]));
  vi.stubGlobal("fetch", fetchMock);
  const { result } = renderHook(() => useInvitations(), { wrapper });
  await waitFor(() => expect(result.current.data).toEqual([]));
  expect(fetchMock).toHaveBeenCalled();
});

it("drops the role overlay once the replica shows the stored role", /** The overlay leaves once the replica shows the stored role. */ async () => {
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
  const { result, rerender } = renderHook(() => ({ people: usePeople(), role: useSetPersonRole() }), { wrapper });
  await act(async () => {
    await result.current.role.mutateAsync({ userId: "user_dev", role: "dev" });
  });
  expect(result.current.people.data?.people[0]?.role).toBe("dev");
  replica.accounts = [{ ...ACCOUNT, userId: "user_dev", role: "dev" }];
  rerender();
  await waitFor(() => expect(pendingWrites(PEOPLE_WRITES)).toEqual([]));
  expect(result.current.people.data?.people[0]?.role).toBe("dev");
});

it("shows a sent invitation until the replica lists it", /** A sent invitation stays until the replica lists it. */ async () => {
  replica.accounts = [ACCOUNT];
  replica.invitations = [];
  replica.state = [state(Date.now())];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    expect(init?.method).toBe("POST");
    return Response.json({
      id: "invitation_sent", email: "new@example.com", state: "pending",
      expires_at: new Date(NOW).toISOString(), created_at: new Date(NOW).toISOString(),
    });
  }));
  const { result, rerender } = renderHook(
    () => ({ invitations: useInvitations(), send: useSendInvitation() }),
    { wrapper },
  );
  expect(result.current.invitations.data).toEqual([]);
  await act(async () => {
    await result.current.send.mutateAsync("new@example.com");
  });
  expect(result.current.invitations.data?.[0]?.email).toBe("new@example.com");
  replica.invitations = [{ ...INVITE, invitationId: "invitation_sent", email: "new@example.com" }];
  rerender();
  await waitFor(() => expect(pendingWrites(INVITE_WRITES)).toEqual([]));
});

it("shows a resent invitation until the replica stores its expiry", /** A resent invitation stays until the replica stores its expiry. */ async () => {
  const later = new Date(NOW + 86_400_000).toISOString();
  replica.accounts = [ACCOUNT];
  replica.invitations = [INVITE];
  replica.state = [state(Date.now())];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    expect(init?.method).toBe("POST");
    return Response.json({
      id: INVITE.invitationId, email: INVITE.email, state: "pending",
      expires_at: later, created_at: new Date(NOW).toISOString(),
    });
  }));
  const { result, rerender } = renderHook(
    () => ({ invitations: useInvitations(), change: useChangeInvitation() }),
    { wrapper },
  );
  await act(async () => {
    await result.current.change.mutateAsync({ id: INVITE.invitationId, action: "resend" });
  });
  expect(result.current.invitations.data?.[0]?.expiresAt).toBe(later);
  replica.invitations = [{ ...INVITE, expiresAt: Date.parse(later) }];
  rerender();
  await waitFor(() => expect(pendingWrites(INVITE_WRITES)).toEqual([]));
});

it("leaves an expired resend when a later replica expiry is the answer", /** An expired resend yields to a later replica expiry. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  const sent = new Date(NOW + 86_400_000).toISOString();
  const later = new Date(NOW + 2 * 86_400_000).toISOString();
  replica.accounts = [ACCOUNT];
  replica.invitations = [INVITE];
  replica.state = [state(NOW)];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      return Response.json({
        id: INVITE.invitationId, email: INVITE.email, state: "pending",
        expires_at: sent, created_at: new Date(NOW).toISOString(),
      });
    }
    return Response.json([{
      id: INVITE.invitationId, email: INVITE.email, state: "pending",
      expires_at: new Date(NOW).toISOString(), created_at: new Date(NOW).toISOString(),
    }]);
  }));
  const { result, rerender } = renderHook(
    () => ({ invitations: useInvitations(), change: useChangeInvitation() }),
    { wrapper },
  );
  await act(async () => {
    await result.current.change.mutateAsync({ id: INVITE.invitationId, action: "resend" });
  });
  expect(result.current.invitations.data?.[0]?.expiresAt).toBe(sent);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10_000);
  });
  replica.invitations = [{ ...INVITE, expiresAt: Date.parse(later) }];
  rerender();
  expect(result.current.invitations.data?.[0]?.expiresAt).toBe(later);
});

it("drops an expired resend once the replica no longer lists it", /** An expired resend leaves when the replica drops that invitation.
 * Review: "assert only after the stale REST answer" was shown invalid: with
 * `supersedes: () => false` this test fails on the stale row, so the fallback's
 * answer is already in `data` when the replica drops it. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  const sent = new Date(NOW + 86_400_000).toISOString();
  replica.accounts = [ACCOUNT];
  replica.invitations = [INVITE];
  replica.state = [state(NOW)];
  vi.stubGlobal("fetch", vi.fn(async /** The resend, then the stale row REST still holds. */ (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      return Response.json({
        id: INVITE.invitationId, email: INVITE.email, state: "pending",
        expires_at: sent, created_at: new Date(NOW).toISOString(),
      });
    }
    return Response.json([{
      id: INVITE.invitationId, email: INVITE.email, state: "pending",
      expires_at: new Date(NOW).toISOString(), created_at: new Date(NOW).toISOString(),
    }]);
  }));
  const { result, rerender } = renderHook(
    () => ({ invitations: useInvitations(), change: useChangeInvitation() }),
    { wrapper },
  );
  await act(async () => {
    await result.current.change.mutateAsync({ id: INVITE.invitationId, action: "resend" });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10_000);
  });
  replica.invitations = [];
  rerender();
  expect(result.current.invitations.data).toEqual([]);
});

it("leaves an expired role write when a later replica role is the answer", /** An expired role write yields to a later replica role. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  replica.accounts = [{ ...ACCOUNT, userId: "user_dev", role: "contributor" }];
  replica.state = [state(NOW)];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "PUT") {
      return Response.json({
        user_id: "user_dev", display_name: "Owner", email: "owner@example.com",
        github_username: null, linkedin_url: null, website_url: null,
        role: "dev", is_active: true, created_at: new Date(NOW).toISOString(), has_identity: true,
      });
    }
    return Response.json({
      people: [{
        user_id: "user_dev", display_name: "Owner", email: "owner@example.com",
        github_username: null, linkedin_url: null, website_url: null,
        role: "contributor", is_active: true, created_at: new Date(NOW).toISOString(), has_identity: true,
      }],
      deletion_sync: { checked_at: new Date(NOW).toISOString(), interval_seconds: 10, stale: false },
    });
  }));
  const { result, rerender } = renderHook(() => ({ people: usePeople(), role: useSetPersonRole() }), { wrapper });
  await act(async () => {
    await result.current.role.mutateAsync({ userId: "user_dev", role: "dev" });
  });
  expect(result.current.people.data?.people[0]?.role).toBe("dev");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10_000);
  });
  expect(result.current.people.data?.people[0]?.role).toBe("contributor");
  replica.accounts = [{ ...ACCOUNT, userId: "user_dev", role: "admin" }];
  rerender();
  expect(result.current.people.data?.people[0]?.role).toBe("admin");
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
