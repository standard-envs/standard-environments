import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { redirectOnReauthRequired } from "@/lib/reauth";
import { detailMessage } from "./request-detail";

const totalWire = z.object({
  month: z.string(), organization_id: z.string(), user_id: z.string(), feature: z.string(),
  charge_cents: z.number().int(), runs: z.number().int(), running: z.number().int(),
  in_flight_cents: z.number().int().default(0),
});
const runWire = totalWire.omit({ runs: true, running: true }).extend({
  subject_kind: z.string(), subject_id: z.string(), launched_at: z.string(),
  state: z.enum(["running", "charged", "not_charged"]),
});
const inFlightRunWire = z.object({
  month: z.string(), organization_id: z.string(), user_id: z.string(), feature: z.string(),
  subject_kind: z.string(), subject_id: z.string(), in_flight_cents: z.number().int(),
});
const inFlightWire = z.object({
  as_of: z.string(),
  total_in_flight_cents: z.number().int(),
  by_feature_cents: z.record(z.string(), z.number().int()),
  by_person_cents: z.record(z.string(), z.number().int()),
  by_run: z.array(inFlightRunWire),
});
const totalsWire = z.object({ totals: z.array(totalWire) });
const runsWire = z.object({ runs: z.array(runWire), page: z.number().int(), page_size: z.number().int(), total: z.number().int() });

/** A month's charge for a person, organization and feature. */
export interface ChargeTotal {
  month: string;
  organizationId: string;
  userId: string;
  feature: string;
  chargeCents: number;
  runs: number;
  running: number;
  inFlightCents?: number;
}

/** One run's charge, including the finished attempts of a running run. */
export interface ChargeRun extends Omit<ChargeTotal, "runs" | "running"> {
  subjectKind: string;
  subjectId: string;
  launchedAt: number;
  state: string;
}

/** Live in-flight charge for one active run, in integer cents. */
export interface InFlightRunCharge {
  month: string;
  organizationId: string;
  userId: string;
  feature: string;
  subjectKind: string;
  subjectId: string;
  inFlightCents: number;
}

/** Server-computed live in-flight charges in integer cents only. */
export interface InFlightCharges {
  asOf: string;
  totalInFlightCents: number;
  byFeatureCents: Record<string, number>;
  byPersonCents: Record<string, number>;
  byRun: readonly InFlightRunCharge[];
}

/** Filters for one page of the account's own or a shared organization's runs. */
export interface ChargeRunRequest {
  month: string;
  organizationId?: string;
  userId?: string;
  feature?: string;
  page: number;
}

/** A run page and its count. */
export interface ChargeRuns {
  runs: readonly ChargeRun[];
  page: number;
  pageSize: number;
  total: number;
}

/** Matches `PAGE_SIZE` in `ge_api/routers/charges.py`, which a test holds equal; Zero grows its window by this amount. */
// Review finding declined: a page size, not a cap (Code rule 12): no run is dropped and the next page lists the rest.
export const CHARGE_PAGE_SIZE = 50;

/** A refused charges read with its HTTP status. */
class ChargeRequestError extends Error {
  /** Preserve the response status for the read cache. */
  constructor(message: string, readonly status: number) { super(message); }
}

/** Read a charge-only endpoint. */
async function chargeJson(url: string, signal: AbortSignal): Promise<unknown> {
  const response = await fetch(url, { signal });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    redirectOnReauthRequired(response.status, payload);
    throw new ChargeRequestError(detailMessage(payload) ?? `Charges read failed with HTTP ${response.status}`, response.status);
  }
  return payload;
}

/** Convert the dimensions shared by total and run rows. */
function chargeFromWire(row: Omit<z.infer<typeof totalWire>, "runs" | "running">) {
  return {
    month: row.month,
    organizationId: row.organization_id,
    userId: row.user_id,
    feature: row.feature,
    chargeCents: row.charge_cents,
    inFlightCents: row.in_flight_cents,
  };
}

/** Own totals, or those of a shared organization the viewer owns. */
export async function fetchChargeTotals(organizationId: string | undefined, signal: AbortSignal): Promise<ChargeTotal[]> {
  const url = organizationId ? `${API_BASE_URL}/organizations/${encodeURIComponent(organizationId)}/charges` : `${API_BASE_URL}/charges`;
  const { totals } = totalsWire.parse(await chargeJson(url, signal));
  return totals.map((row) => ({ ...chargeFromWire(row), runs: row.runs, running: row.running }));
}

/** A page in the REST run order, with its matching count. */
export async function fetchChargeRuns(request: ChargeRunRequest, signal: AbortSignal): Promise<ChargeRuns> {
  const params = new URLSearchParams({ month: request.month, page: String(request.page) });
  if (request.organizationId) params.set("organization_id", request.organizationId);
  if (request.userId) params.set("user_id", request.userId);
  if (request.feature) params.set("feature", request.feature);
  const result = runsWire.parse(await chargeJson(`${API_BASE_URL}/charges/runs?${params}`, signal));
  return {
    runs: result.runs.map((row) => ({ ...chargeFromWire(row), subjectKind: row.subject_kind, subjectId: row.subject_id, launchedAt: Date.parse(row.launched_at), state: row.state })),
    page: result.page, pageSize: result.page_size, total: result.total,
  };
}

/** Live in-flight integer cents for the viewer's or owned organization's active runs. */
export async function fetchInFlightCharges(organizationId: string | undefined, month: string, signal: AbortSignal): Promise<InFlightCharges> {
  const params = new URLSearchParams({ month });
  if (organizationId) params.set("organization_id", organizationId);
  const result = inFlightWire.parse(await chargeJson(`${API_BASE_URL}/charges/in-flight?${params}`, signal));
  return {
    asOf: result.as_of,
    totalInFlightCents: result.total_in_flight_cents,
    byFeatureCents: result.by_feature_cents,
    byPersonCents: result.by_person_cents,
    byRun: result.by_run.map((row) => ({
      month: row.month,
      organizationId: row.organization_id,
      userId: row.user_id,
      feature: row.feature,
      subjectKind: row.subject_kind,
      subjectId: row.subject_id,
      inFlightCents: row.in_flight_cents,
    })),
  };
}
