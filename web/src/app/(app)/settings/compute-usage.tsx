"use client";

import { usePathname, useRouter, useSearchParams } from "next/navigation";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  ATTEMPT_SORTS,
  type AttemptSort,
  formatCents,
  formatMicros,
  type Markup,
  STATE_LABELS,
  type UsageMonth,
  type UsageMonthSummary,
  type UsageNumber,
  type UsageTotals,
} from "@/data/compute-usage-client";
import {
  useCloseUsageMonth,
  useCloudRunDays,
  useUsageAccuracy,
  useUsageAttempts,
  useUsageFeatures,
  useUsageMonth,
  useUsageMonths,
  useUsageUsers,
} from "@/data/compute-usage-hooks";

const KINDS = ["estimate", "billed", "allocated"] as const;

/** The drill-down's place, kept in the URL so a reload lands where it was. */
function useDrill() {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const sort = params.get("sort");
  return {
    month: params.get("month"),
    user: params.get("user"),
    feature: params.get("feature"),
    sort: (ATTEMPT_SORTS as readonly string[]).includes(sort ?? "") ? (sort as AttemptSort) : "started",
    page: Math.max(1, Number(params.get("page")) || 1),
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

/** The owner's compute usage books: per-user months, lines and gap, accuracy, attempts. */
export function ComputeUsage() {
  const drill = useDrill();
  const months = useUsageMonths();
  const listed = months.data?.months ?? [];
  const month = drill.month ?? listed[0]?.month ?? null;

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Compute each person ran, from Google&apos;s own bill. Every attempt carries an estimate at
        stop, a billed cost where the bill names its job, and its share of each day&apos;s compute.
        Prices beside each are at the current markup; no basis is chosen for charging yet.
      </p>

      {months.data ? (
        <MonthPicker
          months={listed}
          month={month}
          markup={months.data.markup}
          onPick={(picked) => drill.go({ month: picked, user: null, feature: null, page: null })}
        />
      ) : null}
      {months.isLoading ? <Status>Loading…</Status> : null}
      {months.data && listed.length === 0 ? <Status>No compute is recorded yet.</Status> : null}
      {months.error ? <ErrorLine error={months.error} /> : null}

      {month ? <MonthBooks month={month} closed={listed.find((each) => each.month === month)?.closed ?? false} /> : null}
    </div>
  );
}

function Status({ children }: { children: React.ReactNode }) {
  return (
    <p role="status" className="text-[11.5px] text-faint">
      {children}
    </p>
  );
}

function ErrorLine({ error }: { error: Error }) {
  return (
    <p role="alert" className="font-mono text-[11px] text-err">
      {error.message}
    </p>
  );
}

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
      <span className="text-muted">
        {markup ? `Markup ${markup.multiplier}× (from ${markup.effectiveFrom})` : "No markup row"}
      </span>
    </div>
  );
}

function MonthBooks({ month, closed }: { month: string; closed: boolean }) {
  const drill = useDrill();
  const books = useUsageMonth(month);
  return (
    <>
      {books.data ? <Lines books={books.data} closed={closed} /> : null}
      {books.error ? <ErrorLine error={books.error} /> : null}
      <Users month={month} />
      <Accuracy month={month} />
      <CloudRunDays month={month} />
      {drill.user ? <UserMonth month={month} userId={drill.user} /> : null}
    </>
  );
}

function Money({ micros }: { micros: number | null }) {
  return <span className="font-mono">{micros === null ? "no markup" : formatMicros(micros)}</span>;
}

function Lines({ books, closed }: { books: UsageMonth; closed: boolean }) {
  const services = Object.entries(books.alwaysOnByService);
  return (
    <section aria-label="Lines" className="surface-card space-y-3 p-4 text-[12px]">
      <h2 className="text-[12.5px] font-medium">Lines for {books.month}</h2>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1">
        <dt className="text-muted">Run compute charged to users</dt>
        <dd><Money micros={books.userMicros} /></dd>
        <dt className="text-muted">Platform</dt>
        <dd><Money micros={books.platformMicros} /></dd>
        <dt className="text-muted">Always-on</dt>
        <dd>
          <Money micros={books.alwaysOnMicros} />
          {services.length ? (
            <ul aria-label="Always-on by service" className="text-[11px] text-faint">
              {services.map(([service, micros]) => (
                <li key={service}>
                  {service} <Money micros={micros} />
                </li>
              ))}
            </ul>
          ) : null}
        </dd>
        <dt className="text-muted">Unattributed</dt>
        <dd><Money micros={books.unattributedMicros} /></dd>
        <dt className="text-muted">Credits</dt>
        <dd><Money micros={books.creditsMicros} /></dd>
        <dt className="text-muted">Carried in</dt>
        <dd>
          <Money micros={books.carriedInMicros} />
          {books.carriedInMonths.length ? <span className="text-faint"> from {books.carriedInMonths.join(", ")}</span> : null}
        </dd>
        <dt className="text-muted">Cent rounding</dt>
        <dd><Money micros={books.roundingResidualMicros} /></dd>
      </dl>
      <div>
        <h3 className="text-[11px] font-medium text-faint">Gap: margin at the markup less always-on</h3>
        <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1">
          {KINDS.map((kind) => (
            <div key={kind} className="contents">
              <dt className="text-muted">on {kind}</dt>
              <dd><Money micros={books.gap[kind]} /></dd>
            </div>
          ))}
        </dl>
      </div>
      {books.close ? <ClosedMonth books={books} /> : closed ? null : <CloseMonth books={books} />}
    </section>
  );
}

function ClosedMonth({ books }: { books: UsageMonth }) {
  const close = books.close!;
  return (
    <div aria-label="Month close" className="space-y-1 border-t border-border pt-3">
      <p className="text-muted">
        Closed {close.closedAt.slice(0, 10)} by {close.closedBy}, through export day {close.latestUsageDate ?? "none"}.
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

function CloseMonth({ books }: { books: UsageMonth }) {
  const [confirming, setConfirming] = useState(false);
  const close = useCloseUsageMonth();
  if (!confirming) {
    return (
      <div className="border-t border-border pt-3">
        <Button size="sm" variant="ghost" onClick={() => setConfirming(true)}>
          Close month
        </Button>
      </div>
    );
  }
  return (
    <div role="group" aria-label="Confirm close" className="space-y-2 border-t border-border pt-3">
      <p>
        Closing locks {books.month} for good: its lines and amounts never change again, and later
        restatements land in the next open month. The newest export day imported is{" "}
        {books.latestUsageDate ?? "none"}.
      </p>
      <div className="flex gap-2">
        <Button size="sm" disabled={close.isPending} onClick={() => close.mutate(books.month)}>
          Close {books.month} permanently
        </Button>
        <Button size="sm" variant="ghost" onClick={() => { close.reset(); setConfirming(false); }}>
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
    <span className="font-mono">
      {formatCents(number.cents)}
      {number.atMarkupCents !== null ? <span className="text-faint"> · {formatCents(number.atMarkupCents)}</span> : null}
    </span>
  );
}

function Missing({ totals }: { totals: UsageTotals }) {
  const parts = [
    totals.unpriced ? `${totals.unpriced} unpriced` : null,
    totals.running ? `${totals.running} running` : null,
    totals.pendingExport ? `${totals.pendingExport} pending export` : null,
  ].filter(Boolean);
  return parts.length ? <span className="text-[10.5px] text-warn">{parts.join(" · ")}</span> : null;
}

function TotalsHead({ first }: { first: string }) {
  return (
    <thead className="text-[10.5px] uppercase tracking-wide text-faint">
      <tr>
        <th className="px-3 py-2 font-medium">{first}</th>
        <th className="px-3 py-2 font-medium">Attempts</th>
        {KINDS.map((kind) => (
          <th key={kind} className="px-3 py-2 font-medium">
            {kind} · at markup
          </th>
        ))}
      </tr>
    </thead>
  );
}

function TotalsCells({ totals }: { totals: UsageTotals }) {
  return (
    <>
      <td className="px-3 py-2">
        {totals.attempts} <Missing totals={totals} />
      </td>
      {KINDS.map((kind) => (
        <td key={kind} className="px-3 py-2">
          <NumberCell number={totals[kind]} />
        </td>
      ))}
    </>
  );
}

function Users({ month }: { month: string }) {
  const drill = useDrill();
  const users = useUsageUsers(month);
  return (
    <section className="surface-card overflow-x-auto">
      <table aria-label="Users" className="w-full text-left text-[12px]">
        <TotalsHead first="User" />
        <tbody>
          {users.data?.map((user) => (
            <tr key={user.userId} className="border-t border-border" aria-selected={drill.user === user.userId}>
              <td className="px-3 py-2">
                <button
                  type="button"
                  className="text-accent"
                  onClick={() => drill.go({ user: user.userId, feature: null, page: null })}
                >
                  {user.displayName ?? user.userId}
                </button>
              </td>
              <TotalsCells totals={user} />
            </tr>
          ))}
        </tbody>
      </table>
      {users.data?.length === 0 ? <p className="p-3 text-[11.5px] text-faint">No attempts started this month.</p> : null}
      {users.error ? <ErrorLine error={users.error} /> : null}
    </section>
  );
}

function Accuracy({ month }: { month: string }) {
  const rows = useUsageAccuracy(month);
  return (
    <section className="surface-card overflow-x-auto">
      <table aria-label="Accuracy" className="w-full text-left text-[12px]">
        <thead className="text-[10.5px] uppercase tracking-wide text-faint">
          <tr>
            <th className="px-3 py-2 font-medium">Lane</th>
            <th className="px-3 py-2 font-medium">Estimate vs billed</th>
            <th className="px-3 py-2 font-medium">Estimate vs allocated</th>
          </tr>
        </thead>
        <tbody>
          {rows.data?.map((row) => (
            <tr key={row.lane} className="border-t border-border">
              <td className="px-3 py-2 font-mono">{row.lane}</td>
              <td className="px-3 py-2">
                {row.billedAttempts
                  ? `${formatCents(row.estimateForBilledCents)} vs ${formatCents(row.billedCents)} (${row.billedAttempts})`
                  : <Chip>not billed per run</Chip>}
              </td>
              <td className="px-3 py-2">
                {row.allocatedAttempts
                  ? `${formatCents(row.estimateForAllocatedCents)} vs ${formatCents(row.allocatedCents)} (${row.allocatedAttempts})`
                  : <Chip>pending export</Chip>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {rows.error ? <ErrorLine error={rows.error} /> : null}
    </section>
  );
}

/** Cloud Run is billed as a daily pool, so a pool well above its estimates flags an unmetered execution. */
function CloudRunDays({ month }: { month: string }) {
  const rows = useCloudRunDays(month);
  if (rows.data?.length === 0) return null;
  return (
    <section className="surface-card overflow-x-auto">
      <table aria-label="Cloud Run by day" className="w-full text-left text-[12px]">
        <thead className="text-[10.5px] uppercase tracking-wide text-faint">
          <tr>
            <th className="px-3 py-2 font-medium">Day</th>
            <th className="px-3 py-2 font-medium">Jobs pool</th>
            <th className="px-3 py-2 font-medium">Metered estimates</th>
          </tr>
        </thead>
        <tbody>
          {rows.data?.map((row) => (
            <tr key={row.day} className="border-t border-border">
              <td className="px-3 py-2 font-mono">{row.day}</td>
              <td className="px-3 py-2 font-mono">{formatMicros(row.poolMicros)}</td>
              <td className="px-3 py-2">
                {row.executions
                  ? `${formatCents(row.estimateCents)} (${row.executions}${row.unpriced ? `, ${row.unpriced} unpriced` : ""})`
                  : <Chip>no metered execution</Chip>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {rows.error ? <ErrorLine error={rows.error} /> : null}
    </section>
  );
}

function UserMonth({ month, userId }: { month: string; userId: string }) {
  const drill = useDrill();
  const features = useUsageFeatures(month, userId);
  return (
    <section aria-label="User month" className="space-y-3">
      <h2 className="text-[12.5px] font-medium">
        {userId} in {month}
        {drill.feature ? ` · ${drill.feature}` : null}
      </h2>
      <div className="surface-card overflow-x-auto">
        <table aria-label="Features" className="w-full text-left text-[12px]">
          <TotalsHead first="Feature" />
          <tbody>
            {features.data?.map((feature) => (
              <tr key={feature.feature} className="border-t border-border">
                <td className="px-3 py-2">
                  <button
                    type="button"
                    className="text-accent"
                    onClick={() => drill.go({ feature: feature.feature, page: null })}
                  >
                    {feature.feature}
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
    </section>
  );
}

function Attempts({ month, userId }: { month: string; userId: string }) {
  const drill = useDrill();
  const attempts = useUsageAttempts({ month, userId, feature: drill.feature, sort: drill.sort, page: drill.page });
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
        <span className="text-muted">{data ? `${data.total} attempts · page ${data.page} of ${pages}` : ""}</span>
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
              <th key={kind} className="px-3 py-2 font-medium">{kind}</th>
            ))}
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
                <td key={kind} className="px-3 py-2">
                  <NumberCell number={attempt[kind]} />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {attempts.error ? <ErrorLine error={attempts.error} /> : null}
    </div>
  );
}
