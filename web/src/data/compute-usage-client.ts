import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { redirectOnReauthRequired } from "@/lib/reauth";
import { detailMessage } from "./request-detail";

/** Why a number has no value yet; `value` when it has one (`ComputeNumberRead.state`). */
export const NUMBER_STATES = [
  "value",
  "running",
  "unpriced",
  "pending_export",
  "not_billed_per_run",
  "unmatched",
] as const;
export type NumberState = (typeof NUMBER_STATES)[number];

const numberWireSchema = z.object({
  cents: z.number().int().nullable(),
  at_markup_cents: z.number().int().nullable(),
  state: z.enum(NUMBER_STATES),
});

const markupWireSchema = z.object({
  markup_id: z.string(),
  multiplier: z.string(),
  effective_from: z.string(),
});

const totalsWireShape = {
  charged_cents: z.number().int().optional(),
  attempts: z.number().int(),
  estimate_cents: z.number().int(),
  billed_cents: z.number().int(),
  allocated_cents: z.number().int(),
  estimate_at_markup_cents: z.number().int().nullable(),
  billed_at_markup_cents: z.number().int().nullable(),
  allocated_at_markup_cents: z.number().int().nullable(),
  running: z.number().int(),
  unpriced: z.number().int(),
  pending_export: z.number().int(),
  unmatched: z.number().int(),
  gpu_billed_cents: z.number().int(),
  gpu_allocated_cents: z.number().int(),
};
const totalsWireSchema = z.object(totalsWireShape);

const monthsWireSchema = z.object({
  months: z.array(
    z.object({
      month: z.string(),
      closed: z.boolean(),
      ended: z.boolean(),
      latest_usage_date: z.string().nullable(),
    }),
  ),
  markup: markupWireSchema.nullable(),
});

const linesWireSchema = z.object({
  month: z.string(),
  user_micros: z.number().int(),
  platform_micros: z.number().int(),
  always_on_micros: z.number().int(),
  unattributed_micros: z.number().int(),
  credits_micros: z.number().int(),
  carried_in_micros: z.number().int(),
  carried_in_months: z.array(z.string()),
  rounding_residual_micros: z.number().int(),
  latest_usage_date: z.string().nullable(),
  always_on_by_service: z.record(z.string(), z.number().int()),
});

const closeWireSchema = z.object({
  invoice_month: z.string(),
  closed_by: z.string(),
  closed_at: z.string(),
  invoice_micros: z.number().int(),
  invoice_credits_micros: z.number().int(),
  difference_micros: z.number().int(),
  difference_credits_micros: z.number().int(),
  carried_in_micros: z.number().int(),
  carried_in_months: z.array(z.string()),
  rounding_residual_micros: z.number().int(),
  latest_usage_date: z.string().nullable(),
});

const monthWireSchema = z.object({
  lines: linesWireSchema,
  totals: totalsWireSchema,
  gap: z.object({
    estimate_micros: z.number().int().nullable(),
    billed_micros: z.number().int().nullable(),
    allocated_micros: z.number().int().nullable(),
  }),
  markup: markupWireSchema.nullable(),
  close: closeWireSchema.nullable(),
});

const userWireSchema = z.object({
  ...totalsWireShape,
  user_id: z.string(),
});

const organizationWireSchema = z.object({
  ...totalsWireShape,
  organization_id: z.string(),
  name: z.string().nullable(),
  kind: z.string().nullable(),
  created_by: z.string().nullable(),
});

const featureWireSchema = z.object({ ...totalsWireShape, feature: z.string() });

const accuracyWireSchema = z.object({
  lane: z.string(),
  billed_per_run: z.boolean(),
  billed_attempts: z.number().int(),
  estimate_for_billed_cents: z.number().int(),
  billed_cents: z.number().int(),
  allocated_attempts: z.number().int(),
  estimate_for_allocated_cents: z.number().int(),
  allocated_cents: z.number().int(),
});

const cloudRunDayWireSchema = z.object({
  day: z.string(),
  pool_micros: z.number().int(),
  executions: z.number().int(),
  unpriced: z.number().int(),
  estimate_cents: z.number().int(),
});

const attemptWireSchema = z.object({
  attempt_id: z.string(),
  attempt_key: z.string(),
  feature: z.string(),
  lane: z.string(),
  phase: z.string().nullable(),
  machine_type: z.string().nullable(),
  source: z.string(),
  started_at: z.string(),
  running_at: z.string().nullable(),
  ended_at: z.string().nullable(),
  outcome: z.string(),
  reason: z.string().nullable(),
  payer: z.string().nullable(),
  payer_rule_version: z.string().nullable(),
  approximations: z.array(z.string()),
  charge_cents: z.number().int().nullable().optional(),
  estimate: numberWireSchema,
  billed: numberWireSchema,
  allocated: numberWireSchema,
  parts: z.array(
    z.object({
      part: z.string(),
      billed_cents: z.number().int().nullable(),
      allocated_cents: z.number().int().nullable(),
    }),
  ),
});

const attemptsWireSchema = z.object({
  attempts: z.array(attemptWireSchema),
  page: z.number().int(),
  page_size: z.number().int(),
  total: z.number().int(),
  sort: z.string(),
});

/** The REST bodies the page reads, which the stored views are turned into as well. */
export type NumberWire = z.infer<typeof numberWireSchema>;
export type MarkupWire = z.infer<typeof markupWireSchema>;
export type TotalsWire = z.infer<typeof totalsWireSchema>;
export type MonthsWire = z.infer<typeof monthsWireSchema>;
export type MonthWire = z.infer<typeof monthWireSchema>;
export type MonthCloseWire = z.infer<typeof closeWireSchema>;
export type UserWire = z.infer<typeof userWireSchema>;
export type OrganizationWire = z.infer<typeof organizationWireSchema>;
export type FeatureWire = z.infer<typeof featureWireSchema>;
export type AccuracyWire = z.infer<typeof accuracyWireSchema>;
export type CloudRunDayWire = z.infer<typeof cloudRunDayWireSchema>;
export type AttemptWire = z.infer<typeof attemptWireSchema>;
export type AttemptsWire = z.infer<typeof attemptsWireSchema>;

/** Attempts per drill-down page, matching `PAGE_SIZE` in `ge_api/routers/compute_usage.py`. */
export const USAGE_ATTEMPTS_PAGE_SIZE = 50;

export interface UsageNumber {
  readonly cents: number | null;
  readonly atMarkupCents: number | null;
  readonly state: NumberState;
}

export interface Markup {
  readonly multiplier: string;
  readonly effectiveFrom: string;
}

/** A group's three numbers, each beside its price at the markup, and what is missing. */
export interface UsageTotals {
  /** Absent in stored books before version 4. */
  readonly chargedCents?: number;
  readonly attempts: number;
  readonly estimate: UsageNumber;
  readonly billed: UsageNumber;
  readonly allocated: UsageNumber;
  readonly running: number;
  readonly unpriced: number;
  readonly pendingExport: number;
  readonly unmatched: number;
  /** The GPU share of the billed and allocated sums. */
  readonly gpuBilledCents: number;
  readonly gpuAllocatedCents: number;
}

export interface UsageMonthSummary {
  readonly month: string;
  readonly closed: boolean;
  /** Over on the bill day's calendar; only an ended month can be closed. */
  readonly ended: boolean;
  readonly latestUsageDate: string | null;
}

export interface UsageMonths {
  readonly months: readonly UsageMonthSummary[];
  readonly markup: Markup | null;
}

export interface UsageMonthClose {
  readonly closedBy: string;
  readonly closedAt: string;
  readonly invoiceMicros: number;
  readonly invoiceCreditsMicros: number;
  readonly differenceMicros: number;
  readonly differenceCreditsMicros: number;
  readonly carriedInMicros: number;
  readonly carriedInMonths: readonly string[];
  readonly roundingResidualMicros: number;
  readonly latestUsageDate: string | null;
}

export interface UsageMonth {
  readonly month: string;
  readonly userMicros: number;
  readonly platformMicros: number;
  readonly alwaysOnMicros: number;
  readonly alwaysOnByService: Readonly<Record<string, number>>;
  readonly unattributedMicros: number;
  readonly creditsMicros: number;
  readonly carriedInMicros: number;
  readonly carriedInMonths: readonly string[];
  readonly roundingResidualMicros: number;
  readonly latestUsageDate: string | null;
  readonly totals: UsageTotals;
  /** Margin at the markup less always-on cost, per cost basis; null with no markup. */
  readonly gap: { readonly estimate: number | null; readonly billed: number | null; readonly allocated: number | null };
  readonly markup: Markup | null;
  readonly close: UsageMonthClose | null;
}

/** The user-month that holds attempts no person launched (the API's `platform`). */
export const PLATFORM_USER = "platform";

export interface UsageUser extends UsageTotals {
  /** An account id, named through `/identity/names`, or `PLATFORM_USER`. */
  readonly userId: string;
}

/** The row that holds attempts with no organization (the API's `platform`). */
export const PLATFORM_ORGANIZATION = "platform";

export interface UsageOrganization extends UsageTotals {
  readonly organizationId: string;
  readonly name: string | null;
  readonly kind: string | null;
  /** An account id, which names a personal organization. */
  readonly createdBy: string | null;
}

export interface UsageFeature extends UsageTotals {
  readonly feature: string;
}

export interface UsageAccuracy {
  readonly lane: string;
  /** False for a lane Google bills as a pool, never per run (Cloud Run). */
  readonly billedPerRun: boolean;
  readonly billedAttempts: number;
  readonly estimateForBilledCents: number;
  readonly billedCents: number;
  readonly allocatedAttempts: number;
  readonly estimateForAllocatedCents: number;
  readonly allocatedCents: number;
}

/** One day's Cloud Run jobs pool beside the estimates of the executions metered that day. */
export interface CloudRunDay {
  readonly day: string;
  readonly poolMicros: number;
  readonly executions: number;
  readonly unpriced: number;
  readonly estimateCents: number;
}

export interface UsageAttempt {
  /** Null for no charge, absent in a pre-v4 stored attempt. */
  readonly chargeCents?: number | null;
  readonly attemptId: string;
  readonly attemptKey: string;
  readonly feature: string;
  readonly lane: string;
  readonly phase: string | null;
  readonly machineType: string | null;
  readonly source: string;
  readonly startedAt: string;
  readonly endedAt: string | null;
  readonly outcome: string;
  readonly reason: string | null;
  readonly payer: string | null;
  readonly payerRuleVersion: string | null;
  readonly approximations: readonly string[];
  readonly estimate: UsageNumber;
  readonly billed: UsageNumber;
  readonly allocated: UsageNumber;
  readonly parts: readonly UsagePart[];
}

/** One part an attempt ran on (`gpu:<model>`, `cpu`, `memory`, `disk`, `address`, `other`). */
export interface UsagePart {
  readonly part: string;
  readonly billedCents: number | null;
  readonly allocatedCents: number | null;
}

/** A part as the page names it: "GPU · Nvidia L4", "CPU", "Memory", "Disk", "Public address", "Other". */
export function partLabel(part: string): string {
  if (part.startsWith("gpu:")) return `GPU · ${part.slice(4).replace(/ GPU$/, "")}`;
  return { cpu: "CPU", memory: "Memory", disk: "Disk", address: "Public address" }[part] ?? "Other";
}

export const ATTEMPT_SORTS = ["started", "estimate", "billed", "outcome"] as const;
export type AttemptSort = (typeof ATTEMPT_SORTS)[number];

export interface UsageAttempts {
  readonly attempts: readonly UsageAttempt[];
  readonly page: number;
  readonly pageSize: number;
  readonly total: number;
}

/** A compute usage request the API refused, with its status and detail. */
export class ComputeUsageRequestError extends Error {
  /** Keep the API's *message* and the HTTP *status* it answered with. */
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ComputeUsageRequestError";
  }
}

/** GET or POST one compute usage route and return its JSON, or throw its error. */
async function usageJson(path: string, init?: RequestInit): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}/admin/compute-usage${path}`, init);
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) {
    redirectOnReauthRequired(result.status, payload);
    throw new ComputeUsageRequestError(
      detailMessage(payload) ?? `Compute usage request failed with HTTP ${result.status}`,
      result.status,
    );
  }
  return payload;
}

/** One wire number as the page reads it. */
function usageNumber(wire: z.infer<typeof numberWireSchema>): UsageNumber {
  return { cents: wire.cents, atMarkupCents: wire.at_markup_cents, state: wire.state };
}

/** A summed number is a value; what it lacks is counted beside it, not hidden in it. */
function summed(cents: number, atMarkup: number | null): UsageNumber {
  return { cents, atMarkupCents: atMarkup, state: "value" };
}

/** A wire totals row as the page reads it. */
function totals(wire: z.infer<typeof totalsWireSchema>): UsageTotals {
  return {
    chargedCents: wire.charged_cents,
    attempts: wire.attempts,
    estimate: summed(wire.estimate_cents, wire.estimate_at_markup_cents),
    billed: summed(wire.billed_cents, wire.billed_at_markup_cents),
    allocated: summed(wire.allocated_cents, wire.allocated_at_markup_cents),
    running: wire.running,
    unpriced: wire.unpriced,
    pendingExport: wire.pending_export,
    unmatched: wire.unmatched,
    gpuBilledCents: wire.gpu_billed_cents,
    gpuAllocatedCents: wire.gpu_allocated_cents,
  };
}

/** The wire markup as the page reads it, or null. */
function markup(wire: z.infer<typeof markupWireSchema> | null): Markup | null {
  return wire && { multiplier: wire.multiplier, effectiveFrom: wire.effective_from };
}

/** A wire close row as the page reads it. */
function monthClose(wire: z.infer<typeof closeWireSchema>): UsageMonthClose {
  return {
    closedBy: wire.closed_by,
    closedAt: wire.closed_at,
    invoiceMicros: wire.invoice_micros,
    invoiceCreditsMicros: wire.invoice_credits_micros,
    differenceMicros: wire.difference_micros,
    differenceCreditsMicros: wire.difference_credits_micros,
    carriedInMicros: wire.carried_in_micros,
    carriedInMonths: wire.carried_in_months,
    roundingResidualMicros: wire.rounding_residual_micros,
    latestUsageDate: wire.latest_usage_date,
  };
}

/** Every month with recorded compute, newest first, and the markup in effect. */
export async function fetchUsageMonths(signal?: AbortSignal): Promise<UsageMonths> {
  return usageMonths(monthsWireSchema.parse(await usageJson("/months", { signal })));
}

/** The month list body as the page reads it. */
export function usageMonths(wire: MonthsWire): UsageMonths {
  return {
    months: wire.months.map((each) => ({
      month: each.month,
      closed: each.closed,
      ended: each.ended,
      latestUsageDate: each.latest_usage_date,
    })),
    markup: markup(wire.markup),
  };
}

/** One month's lines, totals, gap and close. */
export async function fetchUsageMonth(month: string, signal?: AbortSignal): Promise<UsageMonth> {
  return usageMonth(monthWireSchema.parse(await usageJson(`/months/${month}`, { signal })));
}

/** One month's body as the page reads it. */
export function usageMonth(wire: MonthWire): UsageMonth {
  const lines = wire.lines;
  return {
    month: lines.month,
    userMicros: lines.user_micros,
    platformMicros: lines.platform_micros,
    alwaysOnMicros: lines.always_on_micros,
    alwaysOnByService: lines.always_on_by_service,
    unattributedMicros: lines.unattributed_micros,
    creditsMicros: lines.credits_micros,
    carriedInMicros: lines.carried_in_micros,
    carriedInMonths: lines.carried_in_months,
    roundingResidualMicros: lines.rounding_residual_micros,
    latestUsageDate: lines.latest_usage_date,
    totals: totals(wire.totals),
    gap: {
      estimate: wire.gap.estimate_micros,
      billed: wire.gap.billed_micros,
      allocated: wire.gap.allocated_micros,
    },
    markup: markup(wire.markup),
    close: wire.close && monthClose(wire.close),
  };
}

/** Each organization's totals for *month*. */
export async function fetchUsageOrganizations(month: string, signal?: AbortSignal): Promise<UsageOrganization[]> {
  return z.array(organizationWireSchema).parse(await usageJson(`/months/${month}/organizations`, { signal })).map(usageOrganization);
}

/** One organization's row as the page reads it. */
export function usageOrganization(row: OrganizationWire): UsageOrganization {
  return { ...totals(row), organizationId: row.organization_id, name: row.name, kind: row.kind, createdBy: row.created_by };
}

/** *path*, asking for one organization's attempts when picked. */
function underOrganization(path: string, organization: string | null): string {
  return organization === null ? path : `${path}?${new URLSearchParams({ organization_id: organization })}`;
}

/** Each person's totals for *month*, under one organization when picked. */
export async function fetchUsageUsers(
  month: string,
  organization: string | null = null,
  signal?: AbortSignal,
): Promise<UsageUser[]> {
  return z.array(userWireSchema).parse(await usageJson(underOrganization(`/months/${month}/users`, organization), { signal })).map(usageUser);
}

/** One person's row as the page reads it. */
export function usageUser(row: UserWire): UsageUser {
  return { ...totals(row), userId: row.user_id };
}

/** Per-lane estimate accuracy for *month*. */
export async function fetchUsageAccuracy(month: string, signal?: AbortSignal): Promise<UsageAccuracy[]> {
  return z.array(accuracyWireSchema).parse(await usageJson(`/months/${month}/accuracy`, { signal })).map(usageAccuracy);
}

/** One lane's accuracy row as the page reads it. */
export function usageAccuracy(row: AccuracyWire): UsageAccuracy {
  return {
    lane: row.lane,
    billedPerRun: row.billed_per_run,
    billedAttempts: row.billed_attempts,
    estimateForBilledCents: row.estimate_for_billed_cents,
    billedCents: row.billed_cents,
    allocatedAttempts: row.allocated_attempts,
    estimateForAllocatedCents: row.estimate_for_allocated_cents,
    allocatedCents: row.allocated_cents,
  };
}

/** Each day's Cloud Run jobs pool beside its metered estimates. */
export async function fetchCloudRunDays(month: string, signal?: AbortSignal): Promise<CloudRunDay[]> {
  return z.array(cloudRunDayWireSchema).parse(await usageJson(`/months/${month}/cloud-run-days`, { signal })).map(cloudRunDay);
}

/** One Cloud Run day as the page reads it. */
export function cloudRunDay(row: CloudRunDayWire): CloudRunDay {
  return {
    day: row.day,
    poolMicros: row.pool_micros,
    executions: row.executions,
    unpriced: row.unpriced,
    estimateCents: row.estimate_cents,
  };
}

/** The route prefix for one person's month. */
function userPath(month: string, userId: string): string {
  return `/months/${month}/users/${encodeURIComponent(userId)}`;
}

/** One person's totals per feature for *month*, under one organization when picked. */
export async function fetchUsageFeatures(
  month: string,
  userId: string,
  organization: string | null = null,
  signal?: AbortSignal,
): Promise<UsageFeature[]> {
  const path = underOrganization(`${userPath(month, userId)}/features`, organization);
  return z.array(featureWireSchema).parse(await usageJson(path, { signal })).map(usageFeature);
}

/** One feature's row as the page reads it. */
export function usageFeature(row: FeatureWire): UsageFeature {
  return { ...totals(row), feature: row.feature };
}

/** One page of a person's attempts for *month*. */
export async function fetchUsageAttempts(
  query: { month: string; userId: string; organization?: string | null; feature: string | null; sort: AttemptSort; page: number },
  signal?: AbortSignal,
): Promise<UsageAttempts> {
  const params = new URLSearchParams({ sort: query.sort, page: String(query.page) });
  if (query.organization) params.set("organization_id", query.organization);
  if (query.feature) params.set("feature", query.feature);
  return usageAttempts(attemptsWireSchema.parse(
    await usageJson(`${userPath(query.month, query.userId)}/attempts?${params}`, { signal }),
  ));
}

/** One page of attempts as the page reads it. */
export function usageAttempts(wire: AttemptsWire): UsageAttempts {
  return {
    page: wire.page,
    pageSize: wire.page_size,
    total: wire.total,
    attempts: wire.attempts.map((row) => ({
      attemptId: row.attempt_id,
      chargeCents: row.charge_cents,
      attemptKey: row.attempt_key,
      feature: row.feature,
      lane: row.lane,
      phase: row.phase,
      machineType: row.machine_type,
      source: row.source,
      startedAt: row.started_at,
      endedAt: row.ended_at,
      outcome: row.outcome,
      reason: row.reason,
      payer: row.payer,
      payerRuleVersion: row.payer_rule_version,
      approximations: row.approximations,
      estimate: usageNumber(row.estimate),
      billed: usageNumber(row.billed),
      allocated: usageNumber(row.allocated),
      parts: row.parts.map((part) => ({
        part: part.part,
        billedCents: part.billed_cents,
        allocatedCents: part.allocated_cents,
      })),
    })),
  };
}

/** Close *month* against Google's invoice; the server refuses a second close. */
export async function closeUsageMonth(month: string): Promise<UsageMonthClose> {
  return monthClose(closeWireSchema.parse(await usageJson(`/months/${month}/close`, { method: "POST" })));
}

/** Whole cents as dollars: `$1,234.56`. */
export function formatCents(cents: number): string {
  return (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
}

/** Micro-dollars as dollars, to the cent unless a part of a cent is all there is. */
export function formatMicros(micros: number): string {
  if (micros !== 0 && Math.abs(micros) < 10_000) {
    return `${micros < 0 ? "-" : ""}$${(Math.abs(micros) / 1_000_000).toFixed(6)}`;
  }
  return (micros / 1_000_000).toLocaleString("en-US", { style: "currency", currency: "USD" });
}

/** What a number with no value shows, so a blank never reads as $0.00. */
export const STATE_LABELS: Record<Exclude<NumberState, "value">, string> = {
  running: "running",
  unpriced: "unpriced",
  pending_export: "pending export",
  not_billed_per_run: "not billed per run",
  unmatched: "no bill line",
};
