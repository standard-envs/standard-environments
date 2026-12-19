"use client";

import { useEffect, useRef, useState } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";

import { PersonName, UNNAMED } from "@/components/person-name";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { confirmStripeCheckout } from "@/data/billing-client";
import { invalidateOrganizationBalance } from "@/data/billing-hooks";
import { CHARGE_PAGE_SIZE, type ChargeTotal } from "@/data/charges-client";
import { useChargeRuns, useChargeTotals, useInFlightCharges } from "@/data/charges-hooks";
import { formatCents } from "@/data/compute-usage-client";
import { useBillingOrganizations } from "@/data/organizations-hooks";
import { usePersonNames } from "@/data/person-names-hooks";
import { computeFeatureLabel } from "@/lib/compute-feature-label";
import { useIdentity } from "@/lib/identity";
import { useMarkContent } from "@/lib/page-reads";
import { BalanceCard, type CheckoutNotice } from "./balance-card";

/** Each account's own charges, with shared organization scopes for current owners. */
export function Charges() {
  const { identity } = useIdentity();
  return <AccountCharges key={identity.userId} viewer={identity.userId} email={identity.email} />;
}

/** Keep the chosen scope only while the account owns it. */
function AccountCharges({ viewer, email }: { viewer: string; email?: string | null }) {
  const organizations = useBillingOrganizations(viewer, email);
  const allOrganizations = organizations.error ? [] : organizations.data?.organizations ?? [];
  const owners = allOrganizations.filter(/** Shared organizations the viewer currently owns. */ (org) => org.kind === "shared" && org.role === "owner");
  const personal = allOrganizations.find(/** The viewer's own personal organization. */ (org) => org.kind === "personal" && org.role === "owner");
  const [selected, setSelected] = useState("");
  const [notice, setNotice] = useState<(CheckoutNotice & { organizationId: string }) | null>(null);
  const [handledReturn, setHandledReturn] = useState<string | null>(null);
  const params = useSearchParams();
  const pathname = usePathname();
  const router = useRouter();
  const queryClient = useQueryClient();
  const confirmedSessions = useRef(new Set<string>());
  const mounted = useRef(true);
  useEffect(/** Track component unmount so async confirmation never updates unmounted state. */ () => {
    mounted.current = true;
    return /** Mark component unmounted on teardown. */ () => { mounted.current = false; };
  }, []);

  const checkoutParam = params.get("checkout");
  const orgParam = params.get("org");
  const sessionIdParam = params.get("session_id");
  const paramsText = params.toString();
  const orgsSettled = organizations.data !== undefined && !organizations.error;
  const ownedBillable = [...(personal ? [personal] : []), ...owners];
  const matchedReturnOrg = orgParam
    ? ownedBillable.find(/** Confirm the return org is a personal or shared org owned by this viewer. */ (org) => org.organizationId === orgParam)
    : undefined;
  const matchedReturnOrgId = matchedReturnOrg?.organizationId;
  const returnKey = checkoutParam && orgsSettled ? JSON.stringify([checkoutParam, orgParam ?? "", sessionIdParam ?? ""]) : null;
  if (!checkoutParam && handledReturn !== null) setHandledReturn(null);
  if (returnKey && returnKey !== handledReturn) {
    setHandledReturn(returnKey);
    if (matchedReturnOrg?.kind === "shared") setSelected(matchedReturnOrg.organizationId);
    if (checkoutParam === "cancelled" && matchedReturnOrg) {
      setNotice({ organizationId: matchedReturnOrg.organizationId, tone: "warn", message: "Checkout cancelled." });
    } else if (checkoutParam === "success" && matchedReturnOrg && sessionIdParam) {
      setNotice({ organizationId: matchedReturnOrg.organizationId, tone: "accent", message: "Confirming checkout…" });
    }
  }

  const organizationId = owners.some(/** Keep the selected shared organization only while owned. */ (org) => org.organizationId === selected)
    ? selected
    : undefined;
  // The choice is dropped only once the list settles without it; while pending or failed the viewer sees their own charges.
  if (selected && !organizationId && organizations.data && !organizations.error) setSelected("");

  const balanceOrg = organizationId
    ? owners.find(/** Match the active shared organization scope. */ (org) => org.organizationId === organizationId)
    : personal;

  useEffect(/** Confirm a validated Stripe Checkout return once per session and strip return query params. */ () => {
    if (!checkoutParam || !orgsSettled) return;
    const next = new URLSearchParams(paramsText);
    next.delete("org");
    next.delete("checkout");
    next.delete("session_id");
    const query = next.toString();
    router.replace(query ? `${pathname}?${query}` : pathname, { scroll: false });

    if (checkoutParam !== "success" || !matchedReturnOrgId || !sessionIdParam) return;
    if (confirmedSessions.current.has(sessionIdParam)) return;
    confirmedSessions.current.add(sessionIdParam);
    void confirmStripeCheckout(matchedReturnOrgId, sessionIdParam).then(
      /** Show the settled status and refresh REST balance fallback when completed. */ (result) => {
        if (result.status === "completed") void invalidateOrganizationBalance(queryClient, viewer, matchedReturnOrgId);
        if (!mounted.current) return;
        if (result.status === "completed") {
          setNotice({ organizationId: matchedReturnOrgId, tone: "ok", message: "Credit added." });
        } else if (result.status === "expired") {
          setNotice({ organizationId: matchedReturnOrgId, tone: "warn", message: "Checkout session expired." });
        } else {
          setNotice({ organizationId: matchedReturnOrgId, tone: "accent", message: "Payment is still processing." });
        }
      },
      /** Surface confirmation errors without retrying or polling. */ (error: unknown) => {
        if (!mounted.current) return;
        setNotice({
          organizationId: matchedReturnOrgId,
          tone: "err",
          message: error instanceof Error ? error.message : "Checkout confirmation failed.",
        });
      },
    );
  }, [checkoutParam, matchedReturnOrgId, orgsSettled, paramsText, pathname, queryClient, router, sessionIdParam, viewer]);

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      {owners.length > 0 ? (
        <label className="grid w-fit gap-1 text-[12px]">
          <span className="text-faint">Scope</span>
          <select className="input" value={organizationId ?? ""} onChange={(event) => setSelected(event.target.value)}>
            <option value="">My charges</option>
            {owners.map((org) => <option key={org.organizationId} value={org.organizationId}>{org.name}</option>)}
          </select>
        </label>
      ) : <h2 className="text-[14px] font-medium">My charges</h2>}
      {organizations.error ? <p role="alert" className="text-[12px] text-err">{organizations.error.message}</p> : null}
      {balanceOrg ? (
        <BalanceCard
          key={`balance:${balanceOrg.organizationId}`}
          viewer={viewer}
          organizationId={balanceOrg.organizationId}
          organizationName={balanceOrg.name}
          kind={balanceOrg.kind}
          notice={notice?.organizationId === balanceOrg.organizationId ? notice : null}
          onClearNotice={/** Clear any prior checkout status banner before starting a new top-up. */ () => setNotice(null)}
        />
      ) : null}
      <ScopeCharges key={organizationId ?? "mine"} viewer={viewer} organizationId={organizationId} />
    </div>
  );
}

/** A scope's months, defaulting to the newest month with charge rows. */
function ScopeCharges({ viewer, organizationId }: { viewer: string; organizationId?: string }) {
  const totals = useChargeTotals(viewer, organizationId);
  const [selected, setSelected] = useState("");
  const months = [...new Set(totals.data?.map((row) => row.month))].sort().reverse();
  const month = months.includes(selected) ? selected : months[0];
  useMarkContent(totals.data !== undefined);
  return (
    <>
      {totals.isLoading ? <p role="status" className="text-[12px] text-faint">Loading…</p> : null}
      {totals.error ? <p role="alert" className="text-[12px] text-err">{totals.error.message}</p> : null}
      {totals.data && !month ? <p role="status" className="text-[12px] text-muted">No charges recorded.</p> : null}
      {month ? (
        <>
          <label className="grid w-fit gap-1 text-[12px]">
            <span className="text-faint">Month</span>
            <select className="input" value={month} onChange={(event) => setSelected(event.target.value)}>
              {months.map((value) => <option key={value} value={value}>{value}</option>)}
            </select>
          </label>
          <MonthCharges key={month} viewer={viewer} organizationId={organizationId} month={month} rows={totals.data!.filter((row) => row.month === month)} />
        </>
      ) : null}
    </>
  );
}

type Sum = { chargeCents: number; inFlightCents: number; runs: number; running: number };

/** Stable composite key identifying one run row across settled and in-flight reads. */
function runKey(run: { organizationId: string; userId: string; feature: string; subjectKind: string; subjectId: string }): string {
  return JSON.stringify([run.organizationId, run.userId, run.feature, run.subjectKind, run.subjectId]);
}

/** Add stored charges and counts, in integer cents. */
function sum(rows: readonly ChargeTotal[]): Sum {
  return rows.reduce(
    (total, row) => ({
      chargeCents: total.chargeCents + row.chargeCents,
      inFlightCents: total.inFlightCents + (row.inFlightCents ?? 0),
      runs: total.runs + row.runs,
      running: total.running + row.running,
    }),
    { chargeCents: 0, inFlightCents: 0, runs: 0, running: 0 },
  );
}

/** Group the current month's rows by person or kind of work. */
function grouped(rows: readonly ChargeTotal[], field: "userId" | "feature") {
  const groups = new Map<string, ChargeTotal[]>();
  for (const row of rows) {
    const bucket = groups.get(row[field]) ?? [];
    bucket.push(row);
    groups.set(row[field], bucket);
  }
  return [...groups].map(([id, bucket]) => ({ id, ...sum(bucket) })).sort((a, b) => b.chargeCents - a.chargeCents || a.id.localeCompare(b.id));
}

/** One monthly summary and the run filters for its scope. */
function MonthCharges({ viewer, organizationId, month, rows }: { viewer: string; organizationId?: string; month: string; rows: readonly ChargeTotal[] }) {
  const total = sum(rows);
  const people = organizationId ? grouped(rows, "userId") : [];
  const features = grouped(rows, "feature");
  const names = usePersonNames(people.map((person) => person.id));
  const inFlight = useInFlightCharges(viewer, organizationId, month, total.running, `${total.runs}:${total.chargeCents}`);
  const inFlightTotal = total.running > 0 ? (inFlight.data?.totalInFlightCents ?? total.inFlightCents) : 0;
  const inFlightByRun = inFlight.data
    ? new Map(inFlight.data.byRun.map((item) => [runKey(item), item.inFlightCents]))
    : undefined;
  const [user, setUser] = useState("");
  const [feature, setFeature] = useState("");
  const userId = people.some((person) => person.id === user) ? user : undefined;
  const kind = features.some((entry) => entry.id === feature) ? feature : undefined;
  const matched = rows.filter((row) => (!userId || row.userId === userId) && (!kind || row.feature === kind));
  return (
    <>
      <section className="surface-card flex flex-wrap items-center gap-8 p-4" aria-label="Monthly total">
        <div>
          <p className="text-[11px] text-faint">Total charged</p>
          <p className="text-2xl font-semibold tabular-nums text-cost">{formatCents(total.chargeCents)}</p>
        </div>
        {total.running > 0 ? (
          <div>
            <p className="text-[11px] text-faint">In flight</p>
            <p className="text-2xl font-semibold tabular-nums text-accent">{formatCents(inFlightTotal)}</p>
          </div>
        ) : null}
        <div><p className="text-[11px] text-faint">Runs</p><p className="text-lg tabular-nums">{total.runs}</p></div>
        <div><p className="text-[11px] text-faint">Running</p><p className="text-lg tabular-nums">{total.running}</p></div>
        {total.running > 0 ? (
          <Button size="sm" variant="ghost" disabled={inFlight.isFetching} onClick={() => void inFlight.refetch()}>
            Refresh
          </Button>
        ) : null}
      </section>
      {inFlight.error ? <p role="alert" className="text-[12px] text-err">{inFlight.error.message}</p> : null}
      <TotalsTable title="Kinds of work" first="Kind of work" rows={features} label={computeFeatureLabel} showInFlight={total.running > 0} inFlightByKey={inFlight.data?.byFeatureCents} />
      {organizationId ? <TotalsTable title="People" first="Person" rows={people} label={(id) => <PersonName person={names.data?.get(id)} settled={names.isSuccess} />} showInFlight={total.running > 0} inFlightByKey={inFlight.data?.byPersonCents} /> : null}
      <section className="space-y-2">
        <h2 className="text-[14px] font-medium">Runs</h2>
        <div className="flex flex-wrap gap-3 text-[12px]">
          {organizationId ? (
            <label className="grid gap-1"><span className="text-faint">Person</span>
              <select className="input" value={userId ?? ""} onChange={(event) => setUser(event.target.value)}>
                <option value="">All people</option>
                {people.map(({ id }) => <option key={id} value={id}>{names.isSuccess ? names.data?.get(id)?.name ?? UNNAMED : "—"}</option>)}
              </select>
            </label>
          ) : null}
          <label className="grid gap-1"><span className="text-faint">Kind of work</span>
            <select className="input" value={kind ?? ""} onChange={(event) => setFeature(event.target.value)}>
              <option value="">All kinds</option>
              {features.map(({ id }) => <option key={id} value={id}>{computeFeatureLabel(id)}</option>)}
            </select>
          </label>
        </div>
        <RunTable key={JSON.stringify([userId, kind])} viewer={viewer} month={month} organizationId={organizationId} userId={userId} feature={kind} total={sum(matched).runs} names={names} showInFlight={total.running > 0} inFlightByRun={inFlightByRun} />
      </section>
    </>
  );
}

/** One month's rollup by kind of work or person. */
function TotalsTable({ title, first, rows, label, showInFlight, inFlightByKey }: { title: string; first: string; rows: readonly (Sum & { id: string })[]; label: (id: string) => React.ReactNode; showInFlight: boolean; inFlightByKey?: Readonly<Record<string, number>> }) {
  return (
    <section className="space-y-2">
      <h2 className="text-[14px] font-medium">{title}</h2>
      <div className="surface-card overflow-x-auto">
        <table aria-label={title} className="w-full text-left text-[12px]">
          <thead className="text-[10.5px] uppercase tracking-wide text-faint"><tr>
            <th className="px-3 py-2 font-medium">{first}</th>
            <th className="px-3 py-2 text-right font-medium">Runs</th>
            <th className="px-3 py-2 text-right font-medium">Running</th>
            {showInFlight ? <th className="px-3 py-2 text-right font-medium">In flight</th> : null}
            <th className="px-3 py-2 text-right font-medium">Charged</th>
          </tr></thead>
          <tbody>{rows.map((row) => (
            <tr key={row.id} className="border-t border-border">
              <td className="px-3 py-2">{label(row.id)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{row.runs}</td>
              <td className="px-3 py-2 text-right tabular-nums">{row.running}</td>
              {showInFlight ? (
                <td className="px-3 py-2 text-right tabular-nums text-accent">
                  {row.running > 0 ? formatCents(inFlightByKey !== undefined ? (inFlightByKey[row.id] ?? 0) : row.inFlightCents) : "—"}
                </td>
              ) : null}
              <td className="px-3 py-2 text-right tabular-nums text-cost">{formatCents(row.chargeCents)}</td>
            </tr>
          ))}</tbody>
        </table>
      </div>
    </section>
  );
}

/** The run's charge state, including a charged run of zero cents. */
function ChargeState({ state }: { state: string }) {
  if (state === "running") return <Chip tone="accent">Running</Chip>;
  if (state === "charged") return <Chip tone="ok">Charged</Chip>;
  return <Chip tone="neutral">Not charged</Chip>;
}

/** A page of individual runs, reset on filter changes and clamped when totals shrink. */
function RunTable({ viewer, month, organizationId, userId, feature, total, names, showInFlight, inFlightByRun }: { viewer: string; month: string; organizationId?: string; userId?: string; feature?: string; total: number; names: ReturnType<typeof usePersonNames>; showInFlight: boolean; inFlightByRun?: ReadonlyMap<string, number> }) {
  const [selected, setPage] = useState(1);
  const page = selected;
  const result = useChargeRuns(viewer, { month, organizationId, userId, feature, page }, total);
  const data = result.data;
  // Review finding declined: the totals count and the run rows come from tables `sync_charges` writes in one transaction.
  const pages = Math.max(1, Math.ceil((data?.total ?? total) / (data?.pageSize ?? CHARGE_PAGE_SIZE)));
  // Review finding declined: React's own pattern for adjusting state during render, and it converges (`pages` >= 1).
  // Deriving the page from the totals count would block a second page REST has while its totals are stale;
  // the scope reset in `AccountCharges` is the same pattern, and its effective scope is already derived.
  if (data && page > pages) setPage(pages);
  return (
    <div className="surface-card overflow-x-auto">
      <div className="flex items-center gap-2 p-3 text-[12px] text-muted">
        <span className="mr-auto tabular-nums">{data ? `${data.total} runs · page ${page} of ${pages}` : ""}</span>
        <Button size="sm" variant="ghost" disabled={page <= 1} onClick={() => setPage(page - 1)}>Newer</Button>
        <Button size="sm" variant="ghost" disabled={!data || page >= pages} onClick={() => setPage(page + 1)}>Older</Button>
      </div>
      <table aria-label="Runs" className="w-full text-left text-[12px]">
        <thead className="text-[10.5px] uppercase tracking-wide text-faint"><tr>
          <th className="px-3 py-2 font-medium">Run</th>
          <th className="px-3 py-2 font-medium">Launched</th>
          {organizationId ? <th className="px-3 py-2 font-medium">Person</th> : null}
          <th className="px-3 py-2 font-medium">Kind of work</th>
          <th className="px-3 py-2 font-medium">Status</th>
          {showInFlight ? <th className="px-3 py-2 text-right font-medium">In flight</th> : null}
          <th className="px-3 py-2 text-right font-medium">Charged</th>
        </tr></thead>
        <tbody>{data?.runs.map((run) => (
          <tr key={runKey(run)} className="border-t border-border">
            <td className="max-w-64 break-all px-3 py-2"><div className="font-mono text-[11px]">{run.subjectId}</div><div className="text-faint">{run.subjectKind}</div></td>
            <td className="px-3 py-2 whitespace-nowrap text-muted">{new Date(run.launchedAt).toLocaleString()}</td>
            {organizationId ? <td className="px-3 py-2"><PersonName person={names.data?.get(run.userId)} settled={names.isSuccess} /></td> : null}
            <td className="px-3 py-2">{computeFeatureLabel(run.feature)}</td>
            <td className="px-3 py-2"><ChargeState state={run.state} /></td>
            {showInFlight ? (
              <td className="px-3 py-2 text-right tabular-nums text-accent">
                {run.state === "running" ? formatCents(inFlightByRun !== undefined ? (inFlightByRun.get(runKey(run)) ?? 0) : (run.inFlightCents ?? 0)) : "—"}
              </td>
            ) : null}
            <td className="px-3 py-2 text-right tabular-nums text-cost">{formatCents(run.chargeCents)}</td>
          </tr>
        ))}</tbody>
      </table>
      {data && data.runs.length === 0 ? <p role="status" className="p-3 text-[12px] text-muted">No matching runs.</p> : null}
      {result.isLoading ? <p role="status" className="p-3 text-[12px] text-faint">Loading…</p> : null}
      {result.error ? <p role="alert" className="p-3 text-[12px] text-err">{result.error.message}</p> : null}
    </div>
  );
}
