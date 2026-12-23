"use client";

import { useCallback } from "react";
import type { Zero } from "@rocicorp/zero";

import type { Schema } from "../../../services/zero/src/schema";
import { queries, type UsageAttemptsArgs, type ChargeRunsArgs } from "../../../services/zero/src/queries";
import { ZERO_PENDING, ZERO_QUERY_TTL } from "./zero-connection";
import type { ZeroFileView as FileView } from "./zero-dataset-facets";
import { UUID_PATTERN, useZeroDisplay, useZeroRows, type DisplayView, type ZeroBillingOrganization } from "./zero-reads";
import type { ChargeTotal, ChargeRun } from "@/data/charges-client";
import type { StoredAttemptDocument, StoredMarkup, StoredMonthIndexEntry, StoredUsageMonth } from "@/data/compute-usage-stored";

/** One pending invitation to a billing organization; its email reaches the organization's members and the invited account. */
export type ZeroBillingInvitation = { invitationId: string; organizationId: string; email: string; role: string; invitedBy: string; createdAt: number };
/** One organization with every member, as `billingOrganizations.detail` returns it; only page test fixtures still fill `invitations`. */
export type ZeroBillingDetail = ZeroBillingOrganization & { invitations?: ZeroBillingInvitation[] };
/** One invitation to the viewer's own email, with the organization that sent it and the sender's name. */
export type ZeroReceivedInvitation = ZeroBillingInvitation & { organization?: ZeroBillingOrganization | null; inviter?: { displayName?: string | null } | null };

/** The invitations sent to the viewer's own email, live. */
const openReceivedInvitations = (zero: Zero<Schema>) => zero.materialize(queries.billingOrganizations.received({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** An invitation row unchanged; the page maps it to its shape. */
const pickReceivedInvitation = (row: ZeroReceivedInvitation) => row;
/** The invitations the viewer can accept; an empty list is an answer. */
export function useZeroReceivedInvitations(enabled: boolean): ZeroReceivedInvitation[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroReceivedInvitation>("billing-organizations-received", openReceivedInvitations, pickReceivedInvitation, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "billingOrganizations.received" });
}

/** One organization's pending invitations, live. */
const openOrganizationInvitations = (zero: Zero<Schema>, organizationId: string) => zero.materialize(queries.billingOrganizations.invitations({ organizationId }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** An invitation row unchanged; the page maps it to its shape. */
const pickBillingInvitation = (row: ZeroBillingInvitation) => row;
/** One billing organization's pending invitations; an empty list is an answer. */
export function useZeroOrganizationInvitations(organizationId: string | undefined, enabled: boolean): ZeroBillingInvitation[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroBillingInvitation>(organizationId, openOrganizationInvitations, pickBillingInvitation, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "billingOrganizations.invitations" });
}

/** One billing organization with its members, live; REST answers when the replica cannot. */
export function useZeroOrganizationDetail(organizationId: string | undefined, enabled: boolean): ZeroBillingDetail | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const materialize = useCallback((zero: Zero<Schema>) => zero.materialize(queries.billingOrganizations.detail({ organizationId: organizationId as string }), { ttl: ZERO_QUERY_TTL }), [organizationId]);
  return useZeroDisplay(organizationId, materialize, enabled, "billingOrganizations.detail", true) as ZeroBillingDetail | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined;
}

/** One account as the owner reads it. Email is on this row, not on `people.names`. */
export type ZeroPersonAccount = { userId: string; displayName: string | null; email: string | null;
  githubUsername: string | null; linkedinUrl: string | null; websiteUrl: string | null; role: string;
  isActive: boolean; createdAt: number; hasIdentity: boolean; ownerKey: string };
/** One stored pending invitation. */
export type ZeroPersonInvitation = { invitationId: string; email: string; state: string; expiresAt: number;
  createdAt: number; ownerKey: string };
/** The owner's deletion-sync facts and when the pending list was stored. */
export type ZeroPeopleState = { stateId: string; checkedAt: number | null; intervalSeconds: number;
  configured: boolean; invitationsAt: number | null; ownerKey: string };
/** Open the owner's account view. */
const openPeopleAccounts = (zero: Zero<Schema>) => zero.materialize(queries.people.accounts({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open the owner's pending-invitation view. */
const openPeopleInvitations = (zero: Zero<Schema>) => zero.materialize(queries.people.invitations({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open the owner's directory-state view. */
const openPeopleState = (zero: Zero<Schema>) => zero.materialize(queries.people.state({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** An account row unchanged. A new function each render would reopen the view. */
const pickPersonAccount = (row: ZeroPersonAccount): ZeroPersonAccount => row;
/** An invitation row unchanged. A new function each render would reopen the view. */
const pickPersonInvitation = (row: ZeroPersonInvitation): ZeroPersonInvitation => row;
/** A deletion-sync row unchanged. A new function each render would reopen the view. */
const pickPeopleState = (row: ZeroPeopleState): ZeroPeopleState => row;
/** The owner's accounts. An empty list is an answer: a non-owner is sent nothing. */
export function useZeroPeopleAccounts(enabled: boolean): ZeroPersonAccount[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows("people.accounts", openPeopleAccounts, pickPersonAccount, enabled, { emptyIsAnswer: true, read: "people.accounts" });
}
/** The owner's pending invitations. An empty list is an answer once the snapshot exists. */
export function useZeroPeopleInvitations(enabled: boolean): ZeroPersonInvitation[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows("people.invitations", openPeopleInvitations, pickPersonInvitation, enabled, { emptyIsAnswer: true, read: "people.invitations" });
}
/** The owner's deletion-sync row. An empty list means it has not been stored. */
export function useZeroPeopleState(enabled: boolean): ZeroPeopleState[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows("people.state", openPeopleState, pickPeopleState, enabled, { emptyIsAnswer: true, read: "people.state" });
}

/** The owner's stored month index; `ready` once the first backfill stored every listed month. */
export type ZeroComputeUsageState = { id: string; ready: boolean; monthIndex: StoredMonthIndexEntry[]; ownerKey: string };
/** One month's stored books before markup. */
export type ZeroComputeUsageMonth = { month: string; document: StoredUsageMonth; ownerKey: string };
/** One stored markup row, future effective dates included. */
export type ZeroComputeUsageMarkup = StoredMarkup & { ownerKey: string };
/** A waiting rewrite of a month's lines or view; a view ask with no month covers every month. */
export type ZeroComputeUsageAsk = { askId: number; month: string | null; ownerKey: string };
/** The ids of the month-scoped reads, so one month's three reads keep apart deadlines. */
const usageId = (read: string, month: string | null) => (month === null ? undefined : `${read}:${month}`);
/** The month an id from `usageId` names. */
const usageMonth = (id: string) => id.slice(id.indexOf(":") + 1);
/** Open the owner's month index view. */
const openUsageIndex = (zero: Zero<Schema>) => zero.materialize(queries.computeUsage.index({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open one month's stored books. */
const openUsageMonth = (zero: Zero<Schema>, id: string) => zero.materialize(queries.computeUsage.month({ month: usageMonth(id) }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open the owner's markup rows. */
const openUsageMarkups = (zero: Zero<Schema>) => zero.materialize(queries.computeUsage.markups({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open the probe for a waiting rewrite of one month's lines. */
const openUsagePendingMonths = (zero: Zero<Schema>, id: string) => zero.materialize(queries.computeUsage.pendingMonths({ month: usageMonth(id) }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open the probe for a waiting rebuild of one month's view. */
const openUsagePendingViews = (zero: Zero<Schema>, id: string) => zero.materialize(queries.computeUsage.pendingViews({ month: usageMonth(id) }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** An index row unchanged. */
const pickUsageState = (row: ZeroComputeUsageState): ZeroComputeUsageState => row;
/** A month row unchanged. */
const pickUsageMonth = (row: ZeroComputeUsageMonth): ZeroComputeUsageMonth => row;
/** A markup row unchanged. */
const pickUsageMarkup = (row: ZeroComputeUsageMarkup): ZeroComputeUsageMarkup => row;
/** An ask row unchanged. */
const pickUsageAsk = (row: ZeroComputeUsageAsk): ZeroComputeUsageAsk => row;
/** The owner's month index row; an empty list is the refusal a non-owner gets. */
export function useZeroComputeUsageIndex(enabled: boolean): ZeroComputeUsageState[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows("computeUsage.index", openUsageIndex, pickUsageState, enabled, { emptyIsAnswer: true, read: "computeUsage.index" });
}
/** One month's stored books; an empty list means no view is stored for it. */
export function useZeroComputeUsageMonth(month: string | null, enabled: boolean): ZeroComputeUsageMonth[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(usageId("computeUsage.month", month), openUsageMonth, pickUsageMonth, enabled, { emptyIsAnswer: true, read: "computeUsage.month" });
}
/** The owner's markup rows; an empty list means there is no markup. */
export function useZeroComputeUsageMarkups(enabled: boolean): ZeroComputeUsageMarkup[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows("computeUsage.markups", openUsageMarkups, pickUsageMarkup, enabled, { emptyIsAnswer: true, read: "computeUsage.markups" });
}
/** At most one waiting rewrite of the month's lines; empty when none waits. */
export function useZeroComputeUsagePendingMonths(month: string | null, enabled: boolean): ZeroComputeUsageAsk[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(usageId("computeUsage.pendingMonths", month), openUsagePendingMonths, pickUsageAsk, enabled, { emptyIsAnswer: true, read: "computeUsage.pendingMonths" });
}
/** At most one waiting rebuild of the month's view; empty when none waits. */
export function useZeroComputeUsagePendingViews(month: string | null, enabled: boolean): ZeroComputeUsageAsk[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(usageId("computeUsage.pendingViews", month), openUsagePendingViews, pickUsageAsk, enabled, { emptyIsAnswer: true, read: "computeUsage.pendingViews" });
}
/** Arguments for one bounded window of a person's stored compute usage attempts. */
export type ZeroComputeUsageAttemptsArgs = UsageAttemptsArgs;
/** One stored compute usage attempt row from `compute_usage_attempt_views`. */
export type ZeroComputeUsageAttempt = { attemptId: string; document: StoredAttemptDocument; ownerKey: string };
/** Open one sorted window of a person's stored attempts, keyed by its serialised args. */
const openUsageAttempts = (zero: Zero<Schema>, key: string) =>
  zero.materialize(queries.computeUsage.attempts(JSON.parse(key) as ZeroComputeUsageAttemptsArgs), { ttl: ZERO_QUERY_TTL }) as FileView;
/** An attempt view row copied to the fields the drill-down needs. */
const pickUsageAttempt = ({ attemptId, document, ownerKey }: ZeroComputeUsageAttempt): ZeroComputeUsageAttempt => ({ attemptId, document, ownerKey });
/** One user-month's stored attempts in REST's sort order, bounded to *args.limit*. */
export function useZeroComputeUsageAttempts(
  args: ZeroComputeUsageAttemptsArgs | undefined,
  enabled: boolean,
): ZeroComputeUsageAttempt[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(args ? JSON.stringify(args) : undefined, openUsageAttempts, pickUsageAttempt, enabled, {
    emptyIsAnswer: true,
    read: "computeUsage.attempts",
  });
}

/** Own charge totals, live. */
const openMineCharges = (zero: Zero<Schema>) => zero.materialize(queries.charges.mine({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** One shared organization's owner-only totals. */
const openOrganizationCharges = (zero: Zero<Schema>, organizationId: string) => zero.materialize(queries.charges.organization({ organizationId }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Pass through the charge-only total row. */
const pickChargeTotal = (row: ChargeTotal) => row;
/** Totals for the account or the selected organization; an empty result is an answer. */
export function useZeroChargeTotals(organizationId: string | undefined, enabled: boolean) {
  return useZeroRows(organizationId ?? "mine", organizationId ? openOrganizationCharges : openMineCharges, pickChargeTotal, enabled, {
    emptyIsAnswer: true, fallbackOnDisconnect: true, read: organizationId ? "charges.organization" : "charges.mine",
  });
}
/** A window of the selected month's newest runs. */
const openChargeRuns = (zero: Zero<Schema>, key: string) => zero.materialize(queries.charges.runs(JSON.parse(key) as ChargeRunsArgs), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Pass through the charge-only run row. */
const pickChargeRun = (row: ChargeRun) => row;
/** The live window, keyed by all query arguments. */
export function useZeroChargeRuns(args: ChargeRunsArgs | undefined, enabled: boolean) {
  return useZeroRows(args ? JSON.stringify(args) : undefined, openChargeRuns, pickChargeRun, enabled, {
    emptyIsAnswer: true, fallbackOnDisconnect: true, read: "charges.runs",
  });
}

/** One personal or shared organization's plan and ledger-kept balance, for its owners. */
export type ZeroOrganizationBalance = { organizationId: string; plan: string; balanceCents: number };
/** One personal or shared organization's live balance; non-UUIDs and disconnects fall back to REST. */
export function useZeroOrganizationBalance(
  organizationId: string | undefined,
  enabled: boolean,
): ZeroOrganizationBalance | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const valid = organizationId && UUID_PATTERN.test(organizationId) ? organizationId.toLowerCase() : undefined;
  const materialize = useCallback(
    /** Open the owner-scoped organization balance view in Zero. */
    (zero: Zero<Schema>) => zero.materialize(queries.charges.balance({ organizationId: valid as string }), { ttl: ZERO_QUERY_TTL }) as DisplayView,
    [valid],
  );
  return useZeroDisplay(valid, materialize, enabled && valid !== undefined, "charges.balance", true) as
    | ZeroOrganizationBalance
    | { zeroReadRevokedAt: number }
    | typeof ZERO_PENDING
    | undefined;
}
