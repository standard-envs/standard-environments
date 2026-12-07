import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroComputeUsageAttemptsArgs } from "@/lib/zero-reads";
import { useUsageAttempts, useUsageFeatures, useUsageOrganizations, useUsageUsers } from "./compute-usage-hooks";
import { emptyUsageMonth, type StoredUsageMonth } from "./compute-usage-stored";

const replica = vi.hoisted(() => ({
  month: [] as unknown[],
  attempts: [] as unknown,
  calls: [] as Array<{ args: ZeroComputeUsageAttemptsArgs | undefined; enabled: boolean }>,
  index: [{ id: "months", ready: true, monthIndex: [], ownerKey: "audience:owner" }],
  none: [] as unknown[],
}));

vi.mock("@/lib/zero-reads", () => ({
  useZeroComputeUsageIndex: () => replica.index,
  useZeroComputeUsageMarkups: () => replica.none,
  useZeroComputeUsageMonth: () => replica.month,
  useZeroComputeUsagePendingMonths: () => replica.none,
  useZeroComputeUsagePendingViews: () => replica.none,
  useZeroComputeUsageAttempts: (args: ZeroComputeUsageAttemptsArgs | undefined, enabled: boolean) => {
    replica.calls.push({ args, enabled });
    return enabled ? replica.attempts : undefined;
  },
  isZeroRevoked: () => false,
}));

const MONTH = "2026-11";

/** A group's stored sums over *attempts*. */
const totals = (attempts: number) => ({
  attempts, estimate_cents: attempts * 10, billed_cents: 0, allocated_cents: 0,
  running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0,
});

const BOOKS: StoredUsageMonth = {
  ...emptyUsageMonth(MONTH),
  users: [{ user_id: "alice", ...totals(3) }, { user_id: "bob", ...totals(1) }],
  user_features: {
    alice: [{ feature: "harbor_run", ...totals(2) }, { feature: "analysis", ...totals(1) }],
    bob: [{ feature: "harbor_run", ...totals(1) }],
  },
  organizations: [
    {
      organization_id: "lab", name: "Lab", kind: "shared", created_by: "bob", ...totals(3),
      users: [{ user_id: "alice", ...totals(2) }, { user_id: "bob", ...totals(1) }],
      user_features: { alice: [{ feature: "harbor_run", ...totals(2) }], bob: [{ feature: "harbor_run", ...totals(1) }] },
    },
    {
      organization_id: "home", name: "Personal", kind: "personal", created_by: "alice", ...totals(1),
      users: [{ user_id: "alice", ...totals(1) }],
      user_features: { alice: [{ feature: "analysis", ...totals(1) }] },
    },
  ],
};

/** One stored attempt row, as `attempt_document` stores it. */
const row = (key: string) => ({
  document: {
    attempt_id: key, attempt_key: key, feature: "harbor_run", lane: "gcpbatch", phase: "run", machine_type: null,
    source: "live", started_at: "2026-11-10T10:00:00Z", running_at: null, ended_at: null, outcome: "running", reason: null,
    payer: null, payer_rule_version: null, approximations: [], parts: [],
    estimate: { cents: 10, state: "value" }, billed: { cents: null, state: "running" }, allocated: { cents: null, state: "running" },
  },
});

/** Every read of alice's month under *organization*, in a fresh query client. */
function open(organization: string | null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The client's provider around the hooks. */
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  return renderHook(
    (picked: string | null) => ({
      organizations: useUsageOrganizations(MONTH),
      users: useUsageUsers(MONTH, picked),
      features: useUsageFeatures(MONTH, "alice", picked),
      attempts: useUsageAttempts({ month: MONTH, userId: "alice", organization: picked, feature: null, sort: "started", page: 1 }),
    }),
    { initialProps: organization, wrapper },
  );
}

beforeEach(() => {
  replica.month = [{ month: MONTH, ownerKey: "audience:owner", document: BOOKS }];
  replica.attempts = [row("a1"), row("a2")];
  replica.calls = [];
  vi.stubGlobal("fetch", vi.fn());
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("reads one organization's people, features and attempts live, with no GET", () => {
  const { current } = open("lab").result;
  expect(current.organizations.data?.map((each) => [each.organizationId, each.name, each.kind, each.createdBy, each.estimate.cents])).toEqual([
    ["lab", "Lab", "shared", "bob", 30],
    ["home", "Personal", "personal", "alice", 10],
  ]);
  expect(current.users.data?.map((each) => [each.userId, each.attempts])).toEqual([["alice", 2], ["bob", 1]]);
  expect(current.features.data?.map((each) => each.feature)).toEqual(["harbor_run"]);
  expect(replica.calls.at(-1)?.args).toEqual({ month: MONTH, userId: "alice", organizationId: "lab", sort: "started", limit: 2 });
  expect(current.attempts.data?.total).toBe(2);
  expect(fetch).not.toHaveBeenCalled();
});

it("reads everyone's month when no organization is picked", () => {
  const { current } = open(null).result;
  expect(current.users.data?.map((each) => [each.userId, each.attempts])).toEqual([["alice", 3], ["bob", 1]]);
  expect(current.features.data?.map((each) => each.feature)).toEqual(["harbor_run", "analysis"]);
  expect(replica.calls.at(-1)?.args).toEqual({ month: MONTH, userId: "alice", sort: "started", limit: 3 });
});

it("reads an organization with nothing this month as empty rather than waiting", () => {
  const { current } = open("elsewhere").result;
  expect(current.users.data).toEqual([]);
  expect(current.features.data).toEqual([]);
  expect(current.attempts.data).toMatchObject({ total: 0, attempts: [] });
  expect(fetch).not.toHaveBeenCalled();
});

it("waits for a month stored before organizations, and still shows its people", () => {
  replica.month = [{ month: MONTH, ownerKey: "audience:owner", document: { ...BOOKS, organizations: undefined } }];
  const { result, rerender } = open(null);
  expect(result.current.organizations).toMatchObject({ data: undefined, isLoading: true });
  expect(result.current.users.data).toHaveLength(2);
  rerender("lab");
  expect(result.current.users).toMatchObject({ data: undefined, isLoading: true });
  expect(result.current.attempts).toMatchObject({ data: undefined, isLoading: true });
  expect(fetch).not.toHaveBeenCalled();
});

it("never shows the last organization's attempts while the next one's load", () => {
  const { result, rerender } = open("lab");
  expect(result.current.attempts.data?.attempts.map((each) => each.attemptKey)).toEqual(["a1", "a2"]);
  replica.attempts = ZERO_PENDING;
  rerender("home");
  expect(result.current.attempts.data).toBeUndefined();
});
