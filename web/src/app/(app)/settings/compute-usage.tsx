"use client";

import { queryView, useMarkContent } from "@/lib/page-reads";
import { usePathname, useRouter, useSearchParams } from "next/navigation";

import { useState } from "react";

import { PersonName } from "@/components/person-name";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  ATTEMPT_SORTS,
  type AttemptSort,
  formatCents,
  formatMicros,
  type Markup,
  partLabel,
  PLATFORM_ORGANIZATION,
  PLATFORM_USER,
  STATE_LABELS,
  type UsageMonth,
  type UsageMonthSummary,
  type UsageNumber,
  type UsageOrganization,
  type UsagePart,
  type UsageTotals,
} from "@/data/compute-usage-client";
import {
  useCloseUsageMonth,
  useCloudRunDays,
  useMonthCloseSent,
  useUsageAccuracy,
  useUsageAttempts,
  useUsageFeatures,
  useUsageMonth,
  useUsageMonths,
  useUsageOrganizations,
  useUsageUsers,
} from "@/data/compute-usage-hooks";
import { usePersonNames } from "@/data/person-names-hooks";
import { UsageClockProvider } from "@/data/usage-clock";
import { computeFeatureLabel } from "@/lib/compute-feature-label";

const KINDS = ["estimate", "billed", "allocated"] as const;

/** The drill-down's place, kept in the URL so a reload lands where it was. */
function useDrill() {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const sort = params.get("sort");
  // An empty ?month=, ?organization=, ?user= or ?feature= reads as absent; go() updates only the keys in changes.
  return {
    month: params.get("month") || null,
    organization: params.get("organization") || null,
    user: params.get("user") || null,
    feature: params.get("feature") || null,
    sort: (ATTEMPT_SORTS as readonly string[]).includes(sort ?? "") ? (sort as AttemptSort) : "started",
    page: Math.max(1, Number(params.get("page")) || 1),
    /** Set or clear (null) the given query parameters, keeping the rest of the drill-down. */
    go(changes: Record<string, string | null>) {
      const next = new URLSearchParams(params.toString());
      for (const [key, value] of Object.entries(changes)) {
        if (value === null) next.delete(key);
        else next.set(key, value);
      }
      router.replace(`${pathname}?${next.toString()}`, { scroll: false });
    },
  };
}

/** The owner's compute usage books, under one page boundary clock. */
export function ComputeUsage() {
  return <UsageClockProvider><ComputeUsagePage /></UsageClockProvider>;
}

/** The books: per-user months, lines and gap, accuracy, attempts. */
function ComputeUsagePage() {
  const drill = useDrill();
  const months = useUsageMonths();
  const listed = months.data?.months ?? [];
  // A ?month= the list does not hold falls back to the first listed month; it stays while the list loads
  // so a listed deep link needs no wait. An unlisted one shows its empty lines only until the list arrives.
  const named = drill.month && (!months.data || listed.some((each) => each.month === drill.month)) ? drill.month : null;
  const month = named ?? listed[0]?.month ?? null;
  // The selected month's books are the content; with no month to show, the empty list is.
  useMarkContent(queryView(months, { keepsData: true }) === "content" && month === null);

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        The compute each person ran, reconciled with Google&apos;s bill. Every attempt has an
        estimate when it stops, a billed cost when the bill names its job, and its share of the
        day&apos;s compute. Prices are shown at the current markup.
      </p>

      {months.data ? (
        <MonthPicker
          months={listed}
          month={month}
          markup={months.data.markup}
          onPick={(picked) => drill.go({ month: picked, organization: null, user: null, feature: null, page: null })}
        />
      ) : null}
      {months.isLoading ? <Status>Loading…</Status> : null}
      {months.data && listed.length === 0 ? <Status>No compute is recorded yet.</Status> : null}
      {months.error ? <ErrorLine error={months.error} /> : null}

      {month ? <MonthBooks month={month} summary={listed.find((each) => each.month === month)} /> : null}
    </div>
  );
}

/** A quiet status line: loading, or nothing to show. */
function Status({ children }: { children: React.ReactNode }) {
  return (
    <p role="status" className="text-[11.5px] text-faint">
      {children}
    </p>
  );
}

/** A failed request's message, announced to screen readers. */
function ErrorLine({ error }: { error: Error }) {
  return (
    <p role="alert" className="font-mono text-[11px] text-err">
      {error.message}
    </p>
  );
}

/** The month selector, each month marked open or closed, beside the markup in effect. */
function MonthPicker({
  months,
  month,
  markup,
  onPick,
}: {
  months: readonly UsageMonthSummary[];
  month: string | null;
  markup: Markup | null;
  onPick: (month: string) => void;
}) {
  return (
    <div className="flex flex-wrap items-end gap-3 text-[12px]">
      <label className="grid gap-1">
        <span className="text-[10.5px] text-faint">Month</span>
        <select className="input" value={month ?? ""} onChange={(event) => onPick(event.target.value)}>
          {months.map((each) => (
            <option key={each.month} value={each.month}>
              {each.month} · {each.closed ? "Closed" : "Open"}
            </option>
          ))}
        </select>
      </label>
      <Chip tone={markup ? "cost" : "warn"} className="mb-1">
        {markup ? `Markup ${markup.multiplier}× (from ${markup.effectiveFrom})` : "No markup row"}
      </Chip>
    </div>
  );
}

/** A titled part of the books: a heading and one line saying what it answers, over its card. */
function Section({
  label,
  title,
  description,
  aside,
  children,
}: {
  label: string;
  title: React.ReactNode;
  description?: string;
  aside?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <section aria-label={label} className="space-y-2">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div>
          <h2 className="text-[13.5px] font-semibold text-text">{title}</h2>
          {description ? <p className="text-[11.5px] text-muted">{description}</p> : null}
        </div>
        {aside}
      </div>
      {children}
    </section>
  );
}

/** One headline figure of the month, as the analysis report's summary band shows them. */
function Figure({ label, micros }: { label: string; micros: number | null }) {
  const value = micros === null ? "no markup" : formatMicros(micros);
  return (
    <div className="min-w-0 px-4 py-3">
      <dt className="text-xs text-muted">{label}</dt>
      <dd className="mt-1 truncate font-mono text-xl tabular-nums text-text" title={value}>{value}</dd>
    </div>
  );
}

/** One month's books: its lines, organizations, people, accuracy, Cloud Run by day and the drill-down. */
function MonthBooks({ month, summary }: { month: string; summary: UsageMonthSummary | undefined }) {
  const closed = summary?.closed ?? false;
  const drill = useDrill();
  const books = useUsageMonth(month);
  useMarkContent(queryView(books, { keepsData: true }) === "content");
  return (
    <>
      {books.data ? <Lines books={books.data} closed={closed} ended={summary?.ended ?? false} /> : null}
      {books.error ? <ErrorLine error={books.error} /> : null}
      <Organizations month={month} />
      <Users month={month} />
      <Accuracy month={month} />
      <CloudRunDays month={month} />
      {drill.user ? <UserMonth month={month} userId={drill.user} /> : null}
    </>
  );
}

/** Micro-dollars as money, or "no markup" when the markup is missing. */
function Money({ micros }: { micros: number | null }) {
  return <span className="font-mono tabular-nums">{micros === null ? "no markup" : formatMicros(micros)}</span>;
}

/** The month's summary band, where the bill went, the gap, and the close control. */
function Lines({ books, closed, ended }: { books: UsageMonth; closed: boolean; ended: boolean }) {
  const services = Object.entries(books.alwaysOnByService);
  return (
    <Section
      label="Lines"
      title={`Lines for ${books.month}`}
      description="Where Google's bill for the month went, and what the markup leaves after always-on."
      aside={<Chip tone={books.close || closed ? "neutral" : "ok"}>{books.close || closed ? "Closed" : "Open"}</Chip>}
    >
      <div className="surface-card text-[12px]">
        <dl className="grid grid-cols-2 divide-border border-b border-border sm:grid-cols-4 sm:divide-x">
          <Figure label="Cost allocated to people" micros={books.userMicros} />
          <Figure label="Platform" micros={books.platformMicros} />
          <Figure label="Always-on" micros={books.alwaysOnMicros} />
          <Figure label="Gap on billed" micros={books.gap.billed} />
        </dl>
        <div className="grid gap-4 p-4 md:grid-cols-2">
          <dl className="grid grid-cols-[1fr_max-content] gap-x-6 gap-y-1">
            <dt className="text-muted">Total charged</dt>
            <dd className="text-right"><ChargedAmount cents={books.totals.chargedCents} /></dd>
            <dt className="text-muted">Unattributed</dt>
            <dd className="text-right"><Money micros={books.unattributedMicros} /></dd>
            <dt className="text-muted">Credits</dt>
            <dd className="text-right"><Money micros={books.creditsMicros} /></dd>
            <dt className="text-muted">
              Carried in
              {books.carriedInMonths.length ? <span className="text-faint"> from {books.carriedInMonths.join(", ")}</span> : null}
            </dt>
            <dd className="text-right"><Money micros={books.carriedInMicros} /></dd>
            <dt className="text-muted">Cent rounding</dt>
            <dd className="text-right"><Money micros={books.roundingResidualMicros} /></dd>
          </dl>
          <div className="space-y-3">
            {services.length ? (
              <div>
                <h3 className="text-[11px] font-medium text-faint">Always-on by service</h3>
                <ul aria-label="Always-on by service" className="grid grid-cols-[1fr_max-content] gap-x-6 gap-y-1">
                  {services.map(([service, micros]) => (
                    <li key={service} className="contents">
                      <span className="text-muted">{service}</span>
                      <span className="text-right"><Money micros={micros} /></span>
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
            <div>
              <h3 className="text-[11px] font-medium text-faint">Gap: margin at the markup less always-on</h3>
              <dl className="grid grid-cols-[1fr_max-content] gap-x-6 gap-y-1">
                {KINDS.map((kind) => (
                  <div key={kind} className="contents">
                    <dt className="text-muted">on {kind}</dt>
                    <dd className="text-right"><Money micros={books.gap[kind]} /></dd>
                  </div>
                ))}
              </dl>
            </div>
          </div>
        </div>
        <div className="px-4 pb-4">
          {books.close ? (
            <ClosedMonth books={books} />
          ) : closed ? null : ended ? (
            <CloseMonth key={books.month} books={books} />
          ) : (
            <Status>Closes once the month has ended</Status>
          )}
        </div>
      </div>
    </Section>
  );
}

/** A closed month's close row: who closed it and the differences from the invoice. */
function ClosedMonth({ books }: { books: UsageMonth }) {
  const close = books.close!;
  const names = usePersonNames([close.closedBy]);
  return (
    <div aria-label="Month close" className="space-y-1 border-t border-border pt-3">
      <p className="flex flex-wrap items-center gap-1 text-muted">
        <span>Closed {close.closedAt.slice(0, 10)} by</span>
        <PersonName person={names.data?.get(close.closedBy)} settled={names.isSuccess} />
        <span>, through usage day {close.latestUsageDate ?? "none"}.</span>
      </p>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1">
        <dt className="text-muted">Invoice</dt>
        <dd><Money micros={close.invoiceMicros} /></dd>
        <dt className="text-muted">Difference</dt>
        <dd><Money micros={close.differenceMicros} /></dd>
        <dt className="text-muted">Credits difference</dt>
        <dd><Money micros={close.differenceCreditsMicros} /></dd>
      </dl>
    </div>
  );
}

/** The close control: one confirm step, then the permanent close. */
function CloseMonth({ books }: { books: UsageMonth }) {
  const [confirming, setConfirming] = useState(false);
  const close = useCloseUsageMonth();
  // A close on its way or done stays so, even across month switches, until the stored month carries it.
  const closing = useMonthCloseSent(books.month);
  if (!confirming) {
    return (
      <div className="border-t border-border pt-3">
        <Button size="sm" variant="ghost" disabled={closing} onClick={() => setConfirming(true)}>
          Close month
        </Button>
      </div>
    );
  }
  return (
    <div role="group" aria-label="Confirm close" className="space-y-2 border-t border-border pt-3">
      <p>
        Closing locks {books.month} for good: its lines and amounts never change again, and later
        restatements land in the next open month. The newest usage day billed so far is{" "}
        {books.latestUsageDate ?? "none"}.
      </p>
      <div className="flex gap-2">
        <Button size="sm" disabled={closing} onClick={() => close.mutate(books.month)}>
          Close {books.month} permanently
        </Button>
        <Button size="sm" variant="ghost" disabled={closing} onClick={() => { close.reset(); setConfirming(false); }}>
          Cancel
        </Button>
      </div>
      {close.error ? <ErrorLine error={close.error} /> : null}
    </div>
  );
}

/** One number: its cost and its price at the markup, or the state saying why not. */
export function NumberCell({ number }: { number: UsageNumber }) {
  if (number.state !== "value" || number.cents === null) {
    const label = number.state === "value" ? "unpriced" : STATE_LABELS[number.state];
    return <Chip>{label}</Chip>;
  }
  return (
    <span className="whitespace-nowrap font-mono tabular-nums">
      {formatCents(number.cents)}
      {number.atMarkupCents !== null ? <span className="text-faint"> · {formatCents(number.atMarkupCents)}</span> : null}
    </span>
  );
}

/** An attempt's billed or allocated cents by part, GPUs first: "GPU · Nvidia L4 $0.60 · CPU $0.30". */
function PartsLine({ parts, kind }: { parts: readonly UsagePart[]; kind: "billedCents" | "allocatedCents" }) {
  const shown = parts
    .filter((part) => part[kind] !== null)
    .sort((a, b) => Number(b.part.startsWith("gpu:")) - Number(a.part.startsWith("gpu:")));
  if (!shown.length) return null;
  return (
    <div className="whitespace-nowrap text-[10.5px] text-faint">
      {shown.map((part) => `${partLabel(part.part)} ${formatCents(part[kind] ?? 0)}`).join(" · ")}
    </div>
  );
}

/** A group's GPU dollars under its billed or allocated sum, when it ran any. */
function GpuLine({ cents }: { cents: number }) {
  return cents ? <div className="whitespace-nowrap text-[10.5px] text-faint">GPU {formatCents(cents)}</div> : null;
}

/** How many of a row's attempts are unpriced, running, awaiting the export or unmatched. */
function Missing({ totals }: { totals: UsageTotals }) {
  const parts = [
    totals.unpriced ? `${totals.unpriced} unpriced` : null,
    totals.running ? `${totals.running} running` : null,
    totals.pendingExport ? `${totals.pendingExport} pending export` : null,
    totals.unmatched ? `${totals.unmatched} unmatched` : null,
  ].filter(Boolean);
  return parts.length ? <span className="text-[10.5px] text-warn">{parts.join(" · ")}</span> : null;
}

/** The actual charge from the books; a missing value stays unknown. */
function ChargedAmount({ cents }: { cents?: number | null }) {
  // Review finding declined: `== null` is the idiom across `web/src` and no `eqeqeq` rule bars it.
  return <span className="font-mono tabular-nums">{cents == null ? "—" : formatCents(cents)}</span>;
}

/** The header for a totals table whose first column is *first*. */
function TotalsHead({ first }: { first: string }) {
  return (
    <thead className="text-[10.5px] uppercase tracking-wide text-faint">
      <tr>
        <th className="px-3 py-2 font-medium">{first}</th>
        <th className="px-3 py-2 text-right font-medium">Attempts</th>
        {KINDS.map((kind) => (
          <th key={kind} className="px-3 py-2 text-right font-medium">
            {kind} · at markup
          </th>
        ))}
        <th className="px-3 py-2 text-right font-medium">Charged</th>
      </tr>
    </thead>
  );
}

/** A totals row's attempt count and its three numbers. */
function TotalsCells({ totals }: { totals: UsageTotals }) {
  return (
    <>
      <td className="px-3 py-2 text-right tabular-nums">
        {totals.attempts}
        <div><Missing totals={totals} /></div>
      </td>
      {KINDS.map((kind) => (
        <td key={kind} className="px-3 py-2 text-right">
          <NumberCell number={totals[kind]} />
          {kind === "billed" ? <GpuLine cents={totals.gpuBilledCents} /> : null}
          {kind === "allocated" ? <GpuLine cents={totals.gpuAllocatedCents} /> : null}
        </td>
      ))}
      <td className="px-3 py-2 text-right"><ChargedAmount cents={totals.chargedCents} /></td>
    </>
  );
}

/** Who a user-month belongs to: the person as every page names them, or the platform. */
function Who({ userId, names }: { userId: string; names: ReturnType<typeof usePersonNames> }) {
  if (userId === PLATFORM_USER) {
    return (
      <span className="inline-flex items-center gap-1.5">
        <span>Platform</span>
        <Chip>no person</Chip>
      </span>
    );
  }
  return <PersonName person={names.data?.get(userId)} settled={names.isSuccess} />;
}

/** The ids among *userIds* that name an account, leaving out the platform row. */
function personIds(userIds: readonly string[]): string[] {
  return userIds.filter((userId) => userId !== PLATFORM_USER);
}

/** An organization's name: a personal one's person, and Platform for attempts with none. */
function OrganizationName({ row, names }: { row: UsageOrganization; names: ReturnType<typeof usePersonNames> }) {
  const platform = row.organizationId === PLATFORM_ORGANIZATION;
  let name: React.ReactNode = platform ? "Platform" : (row.name ?? row.organizationId);
  if (row.kind === "personal" && row.createdBy) name = <PersonName person={names.data?.get(row.createdBy)} settled={names.isSuccess} />;
  const kind = platform ? "no organization" : row.kind;
  return (
    <span className="inline-flex items-center gap-1.5">
      <span>{name}</span>
      {kind ? <Chip>{kind}</Chip> : null}
    </span>
  );
}

/** The organizations table for a month, each row narrowing the people below to it. */
function Organizations({ month }: { month: string }) {
  const drill = useDrill();
  const organizations = useUsageOrganizations(month);
  const names = usePersonNames(organizations.data?.flatMap((row) => (row.kind === "personal" && row.createdBy ? [row.createdBy] : [])) ?? []);
  return (
    <Section
      label="Organizations"
      title="Organizations"
      aside={
        drill.organization ? (
          <Button size="sm" variant="ghost" onClick={() => drill.go({ organization: null, user: null, feature: null, page: null })}>
            All organizations
          </Button>
        ) : null
      }
    >
      <div className="surface-card overflow-x-auto">
        <table aria-label="Organizations" className="w-full text-left text-[12px]">
          <TotalsHead first="Organization" />
          <tbody>
            {organizations.data?.map((row) => (
              <tr
                key={row.organizationId}
                className={`border-t border-border ${drill.organization === row.organizationId ? "bg-elev" : ""}`}
                aria-selected={drill.organization === row.organizationId}
              >
                <td className="px-3 py-2">
                  <button
                    type="button"
                    className="text-left text-accent hover:underline"
                    onClick={() => drill.go({ organization: row.organizationId, user: null, feature: null, page: null })}
                  >
                    <OrganizationName row={row} names={names} />
                  </button>
                </td>
                <TotalsCells totals={row} />
              </tr>
            ))}
          </tbody>
        </table>
        {organizations.data?.length === 0 ? <p className="p-3 text-[11.5px] text-faint">No attempts started this month.</p> : null}
        {organizations.error ? <ErrorLine error={organizations.error} /> : null}
      </div>
    </Section>
  );
}

/** The people table for a month, each row opening that person's drill-down. */
function Users({ month }: { month: string }) {
  const drill = useDrill();
  const users = useUsageUsers(month, drill.organization);
  const names = usePersonNames(personIds(users.data?.map((user) => user.userId) ?? []));
  return (
    <Section label="People" title="People" description="Each person's attempts started this month, largest estimate first. Pick one to see features and attempts.">
      <div className="surface-card overflow-x-auto">
        <table aria-label="Users" className="w-full text-left text-[12px]">
          <TotalsHead first="Person" />
          <tbody>
            {users.data?.map((user) => (
              <tr
                key={user.userId}
                className={`border-t border-border ${drill.user === user.userId ? "bg-elev" : ""}`}
                aria-selected={drill.user === user.userId}
              >
                <td className="px-3 py-2">
                  <button
                    type="button"
                    className="text-left text-accent hover:underline"
                    onClick={() => drill.go({ user: user.userId, feature: null, page: null })}
                  >
                    <Who userId={user.userId} names={names} />
                  </button>
                </td>
                <TotalsCells totals={user} />
              </tr>
            ))}
          </tbody>
        </table>
        {users.data?.length === 0 ? <p className="p-3 text-[11.5px] text-faint">No attempts started this month.</p> : null}
        {users.error ? <ErrorLine error={users.error} /> : null}
      </div>
    </Section>
  );
}

/** Estimate against billed and against allocated, per lane. */
function Accuracy({ month }: { month: string }) {
  const rows = useUsageAccuracy(month);
  return (
    <Section label="Estimate accuracy" title="Estimate accuracy" description="How close each lane's estimates came to what Google billed.">
    <div className="surface-card overflow-x-auto">
      <table aria-label="Accuracy" className="w-full text-left text-[12px]">
        <thead className="text-[10.5px] uppercase tracking-wide text-faint">
          <tr>
            <th className="px-3 py-2 font-medium">Lane</th>
            <th className="px-3 py-2 text-right font-medium">Estimate vs billed</th>
            <th className="px-3 py-2 text-right font-medium">Estimate vs allocated</th>
          </tr>
        </thead>
        <tbody>
          {rows.data?.map((row) => (
            <tr key={row.lane} className="border-t border-border">
              <td className="px-3 py-2 font-mono">{row.lane}</td>
              <td className="px-3 py-2 text-right tabular-nums">
                {row.billedAttempts
                  ? `${formatCents(row.estimateForBilledCents)} vs ${formatCents(row.billedCents)} (${row.billedAttempts})`
                  : <Chip>{row.billedPerRun ? "pending export" : "not billed per run"}</Chip>}
              </td>
              <td className="px-3 py-2 text-right tabular-nums">
                {row.allocatedAttempts
                  ? `${formatCents(row.estimateForAllocatedCents)} vs ${formatCents(row.allocatedCents)} (${row.allocatedAttempts})`
                  : <Chip>pending export</Chip>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {rows.error ? <ErrorLine error={rows.error} /> : null}
    </div>
    </Section>
  );
}

/** Cloud Run is billed as a daily pool, so a pool well above its estimates flags an unmetered execution. */
function CloudRunDays({ month }: { month: string }) {
  const rows = useCloudRunDays(month);
  if (rows.data?.length === 0 && !rows.error) return null;
  return (
    <Section label="Cloud Run days" title="Cloud Run by day" description="Each day's Cloud Run jobs pool beside the executions metered in it; a pool well above its estimates means an unmetered execution.">
    <div className="surface-card overflow-x-auto">
      <table aria-label="Cloud Run by day" className="w-full text-left text-[12px]">
        <thead className="text-[10.5px] uppercase tracking-wide text-faint">
          <tr>
            <th className="px-3 py-2 font-medium">Day</th>
            <th className="px-3 py-2 text-right font-medium">Jobs pool</th>
            <th className="px-3 py-2 text-right font-medium">Metered estimates</th>
          </tr>
        </thead>
        <tbody>
          {rows.data?.map((row) => (
            <tr key={row.day} className="border-t border-border">
              <td className="px-3 py-2 font-mono">{row.day}</td>
              <td className="px-3 py-2 text-right font-mono tabular-nums">{formatMicros(row.poolMicros)}</td>
              <td className="px-3 py-2 text-right tabular-nums">
                {row.executions
                  ? `${formatCents(row.estimateCents)} (${row.executions}${row.unpriced ? `, ${row.unpriced} unpriced` : ""})`
                  : <Chip>no metered execution</Chip>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {rows.error ? <ErrorLine error={rows.error} /> : null}
    </div>
    </Section>
  );
}

/** One person's month: their features, then their paged attempts. */
function UserMonth({ month, userId }: { month: string; userId: string }) {
  const drill = useDrill();
  const features = useUsageFeatures(month, userId, drill.organization);
  const names = usePersonNames(personIds([userId]));
  return (
    <Section
      label="User month"
      title={
        <span className="inline-flex flex-wrap items-center gap-1.5">
          <Who userId={userId} names={names} />
          <span className="font-normal text-muted">in {month}</span>
          {drill.feature ? <Chip tone="accent">{computeFeatureLabel(drill.feature)}</Chip> : null}
        </span>
      }
      aside={
        <div className="flex gap-2">
          {drill.feature ? (
            <Button size="sm" variant="ghost" onClick={() => drill.go({ feature: null, page: null })}>
              All features
            </Button>
          ) : null}
          <Button size="sm" variant="ghost" onClick={() => drill.go({ user: null, feature: null, page: null })}>
            All people
          </Button>
        </div>
      }
    >
      <div className="space-y-3">
      <div className="surface-card overflow-x-auto">
        <table aria-label="Features" className="w-full text-left text-[12px]">
          <TotalsHead first="Feature" />
          <tbody>
            {features.data?.map((feature) => (
              <tr key={feature.feature} className="border-t border-border">
                <td className="px-3 py-2">
                  <button
                    type="button"
                    className="text-accent hover:underline"
                    onClick={() => drill.go({ feature: feature.feature, page: null })}
                  >
                    {computeFeatureLabel(feature.feature)}
                  </button>
                </td>
                <TotalsCells totals={feature} />
              </tr>
            ))}
          </tbody>
        </table>
        {features.error ? <ErrorLine error={features.error} /> : null}
      </div>
      <Attempts month={month} userId={userId} />
      </div>
    </Section>
  );
}

/** A person's attempts for the month, sorted and paged from the URL. */
function Attempts({ month, userId }: { month: string; userId: string }) {
  const drill = useDrill();
  const attempts = useUsageAttempts({ month, userId, organization: drill.organization, feature: drill.feature, sort: drill.sort, page: drill.page });
  const data = attempts.data;
  const pages = data ? Math.max(1, Math.ceil(data.total / data.pageSize)) : 1;
  return (
    <div className="surface-card overflow-x-auto">
      <div className="flex items-center gap-3 p-3 text-[12px]">
        <label className="flex items-center gap-1">
          <span className="text-[10.5px] text-faint">Sort</span>
          <select className="input" value={drill.sort} onChange={(event) => drill.go({ sort: event.target.value, page: null })}>
            {ATTEMPT_SORTS.map((sort) => (
              <option key={sort} value={sort}>{sort}</option>
            ))}
          </select>
        </label>
        <span className="ml-auto text-muted tabular-nums">{data ? `${data.total} attempts · page ${data.page} of ${pages}` : ""}</span>
        <Button size="sm" variant="ghost" disabled={drill.page <= 1} onClick={() => drill.go({ page: String(drill.page - 1) })}>
          Newer
        </Button>
        <Button size="sm" variant="ghost" disabled={drill.page >= pages} onClick={() => drill.go({ page: String(drill.page + 1) })}>
          Older
        </Button>
      </div>
      <table aria-label="Attempts" className="w-full text-left text-[12px]">
        <thead className="text-[10.5px] uppercase tracking-wide text-faint">
          <tr>
            <th className="px-3 py-2 font-medium">Attempt</th>
            <th className="px-3 py-2 font-medium">Outcome · payer rule</th>
            {KINDS.map((kind) => (
              <th key={kind} className="px-3 py-2 text-right font-medium">{kind}</th>
            ))}
            <th className="px-3 py-2 text-right font-medium">Charged</th>
          </tr>
        </thead>
        <tbody>
          {data?.attempts.map((attempt) => (
            <tr key={attempt.attemptId} className="border-t border-border">
              <td className="px-3 py-2">
                <div className="font-mono text-[11px]">{attempt.attemptKey}</div>
                <div className="text-[10.5px] text-faint">
                  {attempt.startedAt.slice(0, 16).replace("T", " ")} · {attempt.lane}
                  {attempt.machineType ? ` · ${attempt.machineType}` : ""}
                  {attempt.approximations.length ? ` · approximated (${attempt.approximations.join(", ")})` : ""}
                </div>
              </td>
              <td className="px-3 py-2">
                {attempt.outcome}
                {attempt.payer ? ` · ${attempt.payer} pays` : ""}
                {attempt.payerRuleVersion ? <div className="font-mono text-[10.5px] text-faint">rule {attempt.payerRuleVersion}</div> : null}
              </td>
              {KINDS.map((kind) => (
                <td key={kind} className="px-3 py-2 text-right">
                  <NumberCell number={attempt[kind]} />
                  {kind !== "estimate" ? <PartsLine parts={attempt.parts} kind={`${kind}Cents`} /> : null}
                </td>
              ))}
              <td className="px-3 py-2 text-right"><ChargedAmount cents={attempt.chargeCents} /></td>
            </tr>
          ))}
        </tbody>
      </table>
      {attempts.error ? <ErrorLine error={attempts.error} /> : null}
    </div>
  );
}
