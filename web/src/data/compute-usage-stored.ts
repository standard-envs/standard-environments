import type {
  AccuracyWire,
  AttemptsWire,
  AttemptSort,
  AttemptWire,
  CloudRunDayWire,
  FeatureWire,
  MarkupWire,
  MonthCloseWire,
  MonthsWire,
  MonthWire,
  NumberWire,
  OrganizationWire,
  TotalsWire,
  UserWire,
} from "./compute-usage-client";

/** A group's sums before markup, as `month_document` stores `Totals`. */
export type StoredTotals = Omit<TotalsWire, "estimate_at_markup_cents" | "billed_at_markup_cents" | "allocated_at_markup_cents">;

/** One feature's sums before markup for a user-month, ranked by estimate as REST ranks it. */
export type StoredFeatureTotals = StoredTotals & { readonly feature: string };

/** One attempt number before markup, as `attempt_document` stores it. */
export type StoredAttemptNumber = Omit<NumberWire, "at_markup_cents">;

/** One attempt's stored drill-down document before markup (`attempt_document`). */
export type StoredAttemptDocument = Omit<AttemptWire, "estimate" | "billed" | "allocated"> & {
  readonly estimate: StoredAttemptNumber;
  readonly billed: StoredAttemptNumber;
  readonly allocated: StoredAttemptNumber;
};

/** The people of a month or of one organization in it, as `_people` stores them. */
export interface StoredPeople {
  readonly users: readonly (StoredTotals & { readonly user_id: string })[];
  /** Per-user ranked features (v2+); absent on a v1 row awaiting backfill. */
  readonly user_features?: Readonly<Record<string, readonly StoredFeatureTotals[]>>;
}

/** One organization's sums and people for a month, before markup. */
export type StoredOrganization = StoredTotals & StoredPeople & Pick<OrganizationWire, "organization_id" | "name" | "kind" | "created_by">;

/** One month's books before markup, as the worker's view pass stores them (`month_document`). */
export interface StoredUsageMonth extends StoredPeople {
  readonly lines: Omit<MonthWire["lines"], "always_on_by_service"> & {
    /** Ranked by cost; a list, since JSONB reorders an object's keys. */
    readonly always_on_by_service: readonly (readonly [string, number])[];
  };
  readonly totals: StoredTotals;
  /** What users pay, the margin's basis. */
  readonly user_paid: StoredTotals;
  /** Ranked by estimate (v3+); absent on an older row awaiting its rewrite. */
  readonly organizations?: readonly StoredOrganization[];
  readonly accuracy: readonly AccuracyWire[];
  readonly days: readonly CloudRunDayWire[];
  readonly close: MonthCloseWire | null;
}

/** One month in the stored index, newest first, as `month_index` writes it. */
export interface StoredMonthIndexEntry {
  readonly month: string;
  readonly closed: boolean;
  readonly latest_usage_date: string | null;
}

/** One stored markup row; `multiplier` is the numeric's exact decimal text. */
export interface StoredMarkup {
  readonly markupId: string;
  readonly multiplier: string;
  readonly effectiveFrom: string;
}

/** Mirrors `MICROS_PER_CENT` in `ge_core/metering/pricing.py`. */
const MICROS_PER_CENT = 10_000;

const NO_TOTALS: StoredTotals = {
  attempts: 0, charged_cents: 0, estimate_cents: 0, billed_cents: 0, allocated_cents: 0, running: 0, unpriced: 0,
  pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0,
};

/** The books of a month the ledger holds nothing for, as the REST month routes answer it. */
export function emptyUsageMonth(month: string): StoredUsageMonth {
  return {
    lines: {
      month, user_micros: 0, platform_micros: 0, always_on_micros: 0, unattributed_micros: 0, credits_micros: 0,
      carried_in_micros: 0, carried_in_months: [], rounding_residual_micros: 0, latest_usage_date: null,
      always_on_by_service: [],
    },
    totals: NO_TOTALS, user_paid: NO_TOTALS, users: [], user_features: {}, organizations: [], accuracy: [], days: [], close: null,
  };
}

/** *cents* at *multiplier*, whole cents with halves away from zero, as `Markup.price` rounds. */
// Review finding (exponent notation such as 1E-7) does not hold: the multiplier comes only from
// `compute_usage_markup_views`, written as `multiplier::text`, and PostgreSQL prints numeric in
// plain notation; REST's `str(Decimal)` never reaches this parser.
export function priceAtMarkup(cents: number, multiplier: string): number {
  const [whole, fraction = ""] = multiplier.split(".");
  const zero = BigInt(0);
  const scale = BigInt(`1${"0".repeat(fraction.length)}`);
  const product = BigInt(cents) * BigInt(whole + fraction);
  const quotient = product / scale;
  const remainder = product % scale;
  const away = BigInt(2) * (remainder < zero ? -remainder : remainder) >= scale;
  const sign = BigInt(product < zero ? -1 : 1);
  return Number(away ? quotient + sign : quotient);
}

/** The UTC day of *now*, the day `current_markup` is asked about. */
function utcDay(now: number): string {
  return new Date(now).toISOString().slice(0, 10);
}

/** The markup in effect on *now*'s UTC day: the latest one starting by then. */
export function currentMarkup(rows: readonly StoredMarkup[], now: number): StoredMarkup | null {
  const today = utcDay(now);
  let found: StoredMarkup | null = null;
  for (const row of rows) {
    if (row.effectiveFrom <= today && (found === null || row.effectiveFrom > found.effectiveFrom)) found = row;
  }
  return found;
}

/** `ge_core.metering.usage.BILL_DAY`'s zone, held to it by `test_compute_usage_bill_day_web.py`. */
export const BILL_TIME_ZONE = "America/Los_Angeles";

const BILL_DAY = new Intl.DateTimeFormat("en-US", { timeZone: BILL_TIME_ZONE, year: "numeric", month: "2-digit" });

/** The `YYYY-MM` month *at* falls in on the bill day's calendar, as `month_of` reads it. */
function billMonth(at: number): string {
  const parts = BILL_DAY.formatToParts(at);
  /** The value of the formatted part named *type*. */
  const part = (type: string) => parts.find((each) => each.type === type)?.value;
  return `${part("year")}-${part("month")}`;
}

/** The start of *month* in *year* on the bill day's calendar, as 07:00 or 08:00 UTC. */
function billMonthStart(year: number, month: number): number {
  const key = `${year}-${String(month).padStart(2, "0")}`;
  const pdt = Date.UTC(year, month - 1, 1, 7);
  return billMonth(pdt) === key ? pdt : Date.UTC(year, month - 1, 1, 8);
}

/** When the bill day's next month starts after *now*. */
function nextBillMonth(now: number): number {
  const [year, month] = billMonth(now).split("-").map(Number);
  return month === 12 ? billMonthStart(year + 1, 1) : billMonthStart(year, month + 1);
}

/** The next instant the stored books read differently: a month ends or a markup starts. */
export function nextUsageBoundary(rows: readonly StoredMarkup[], now: number): number {
  const today = utcDay(now);
  let next = nextBillMonth(now);
  for (const row of rows) {
    if (row.effectiveFrom > today) next = Math.min(next, Date.parse(`${row.effectiveFrom}T00:00:00Z`));
  }
  return next;
}

/** When the bill day's current month started. */
function lastBillMonth(now: number): number {
  const [year, month] = billMonth(now).split("-").map(Number);
  return billMonthStart(year, month);
}

/** The latest instant the stored books changed: this bill month's start or the current markup's start. */
export function lastUsageBoundary(rows: readonly StoredMarkup[], now: number): number {
  const markup = currentMarkup(rows, now);
  const bill = lastBillMonth(now);
  return markup ? Math.max(bill, Date.parse(`${markup.effectiveFrom}T00:00:00Z`)) : bill;
}

/** The markup row as the REST routes send it. */
function markupWire(markup: StoredMarkup | null): MarkupWire | null {
  return markup && { markup_id: markup.markupId, multiplier: markup.multiplier, effective_from: markup.effectiveFrom };
}

/** Stored sums with each one's price at *markup*, as `_totals` adds them. */
function pricedTotals(totals: StoredTotals, markup: StoredMarkup | null): TotalsWire {
  /** *cents* priced at the markup, or null when none applies. */
  const price = (cents: number) => (markup ? priceAtMarkup(cents, markup.multiplier) : null);
  return {
    ...totals,
    estimate_at_markup_cents: price(totals.estimate_cents),
    billed_at_markup_cents: price(totals.billed_cents),
    allocated_at_markup_cents: price(totals.allocated_cents),
  };
}

/** The `GET /months` body from the stored index at *now*. */
export function storedMonthsWire(index: readonly StoredMonthIndexEntry[], markups: readonly StoredMarkup[], now: number): MonthsWire {
  const current = billMonth(now);
  return {
    months: index.map((entry) => ({ ...entry, ended: entry.month < current })),
    markup: markupWire(currentMarkup(markups, now)),
  };
}

/** The `GET /months/{month}` body from the stored document, priced at *markup*. */
export function storedMonthWire(document: StoredUsageMonth, markup: StoredMarkup | null): MonthWire {
  const lines = document.lines;
  /** Margin at the markup on *cents* of user cost, less always-on cost, as `read_month` takes it. */
  const gap = (cents: number) =>
    markup ? (priceAtMarkup(cents, markup.multiplier) - cents) * MICROS_PER_CENT - lines.always_on_micros : null;
  return {
    lines: { ...lines, carried_in_months: [...lines.carried_in_months], always_on_by_service: Object.fromEntries(lines.always_on_by_service) },
    totals: pricedTotals(document.totals, markup),
    gap: {
      estimate_micros: gap(document.user_paid.estimate_cents),
      billed_micros: gap(document.user_paid.billed_cents),
      allocated_micros: gap(document.user_paid.allocated_cents),
    },
    markup: markupWire(markup),
    close: document.close,
  };
}

/** The `GET /months/{month}/organizations` body, or undefined until the month is rewritten with them. */
export function storedOrganizationsWire(document: StoredUsageMonth, markup: StoredMarkup | null): OrganizationWire[] | undefined {
  return document.organizations?.map((row) => ({
    ...pricedTotals(row, markup),
    organization_id: row.organization_id, name: row.name, kind: row.kind, created_by: row.created_by,
  }));
}

/** The month's people, or one organization's: none when it has no attempts, undefined until the month is rewritten. */
export function storedPeople(document: StoredUsageMonth, organization: string | null): StoredPeople | undefined {
  if (organization === null) return document;
  if (document.organizations === undefined) return undefined;
  return document.organizations.find((row) => row.organization_id === organization) ?? { users: [], user_features: {} };
}

/** The `GET /months/{month}/users` body, already ranked by estimate as REST ranks it. */
export function storedUsersWire(people: StoredPeople, markup: StoredMarkup | null): UserWire[] {
  return people.users.map((row) => ({ ...pricedTotals(row, markup), user_id: row.user_id }));
}

/** One stored attempt number with its price at *markup*, matching `_number` in the router. */
function pricedNumber(number: StoredAttemptNumber, markup: StoredMarkup | null): NumberWire {
  const atMarkup = number.cents !== null && markup !== null ? priceAtMarkup(number.cents, markup.multiplier) : null;
  return { cents: number.cents, at_markup_cents: atMarkup, state: number.state };
}

/** Stored feature rows for *userId*, ignoring inherited `Object.prototype` keys. */
function featuresFor(people: StoredPeople, userId: string): readonly StoredFeatureTotals[] {
  const map = people.user_features;
  return map !== undefined && Object.hasOwn(map, userId) ? map[userId] : [];
}

/** The `GET /months/{month}/users/{userId}/features` body from the stored month, priced at *markup*. */
export function storedFeaturesWire(people: StoredPeople, userId: string, markup: StoredMarkup | null): FeatureWire[] {
  return featuresFor(people, userId).map((row) => ({ ...pricedTotals(row, markup), feature: row.feature }));
}

/** Total attempt count for *userId* (and optional *feature*) from the stored month or organization. */
export function attemptsTotal(people: StoredPeople, userId: string, feature: string | null): number {
  if (feature === null) return people.users.find((row) => row.user_id === userId)?.attempts ?? 0;
  return featuresFor(people, userId).find((row) => row.feature === feature)?.attempts ?? 0;
}

/** The `GET /months/{month}/users/{userId}/attempts` body for one already-sliced page, priced at *markup*. */
export function storedAttemptsWire(
  rows: readonly { readonly document: StoredAttemptDocument }[],
  meta: { readonly page: number; readonly pageSize: number; readonly total: number; readonly sort: AttemptSort },
  markup: StoredMarkup | null,
): AttemptsWire {
  return {
    page: meta.page,
    page_size: meta.pageSize,
    total: meta.total,
    sort: meta.sort,
    attempts: rows.map(({ document }) => ({
      ...document,
      estimate: pricedNumber(document.estimate, markup),
      billed: pricedNumber(document.billed, markup),
      allocated: pricedNumber(document.allocated, markup),
    })),
  };
}
