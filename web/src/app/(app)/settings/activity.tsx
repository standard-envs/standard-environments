"use client";

import { useState } from "react";

import { PersonName } from "@/components/person-name";
import { Chip } from "@/components/ui/chip";
import type { Activity as ActivityData } from "@/data/activity-client";
import { useActivity } from "@/data/activity-hooks";
import { usePersonNames } from "@/data/person-names-hooks";

/** The windows the plugin tables can count over, in days. */
const WINDOWS = [7, 30] as const;
type WindowDays = (typeof WINDOWS)[number];

/** The start of a window `days` long that ends now, as the API reads `since`. */
function sinceDaysAgo(days: number): string {
  return new Date(Date.now() - days * 24 * 60 * 60 * 1000).toISOString();
}

/** The owner's activity view: work running now, and which plugins people launched. */
export function Activity() {
  const [days, setDays] = useState<WindowDays>(30);
  const [since, setSince] = useState(() => sinceDaysAgo(30));
  const activity = useActivity(since);

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Work running now and the plugins people launched, updated as work starts and ends. Who
        is online, which pages people open and the busiest endpoints are on the{" "}
        <a
          className="text-accent underline"
          href="https://console.cloud.google.com/monitoring/dashboards"
          target="_blank"
          rel="noreferrer"
        >
          GE control plane dashboard
        </a>{" "}
        in Cloud Monitoring.
      </p>
      <label className="grid w-fit gap-1 text-[12px]">
        <span className="text-[10.5px] text-faint">Plugin launches over</span>
        <select
          className="input"
          value={days}
          onChange={(event) => {
            const picked = Number(event.target.value) as WindowDays;
            setDays(picked);
            setSince(sinceDaysAgo(picked));
          }}
        >
          {WINDOWS.map((each) => (
            <option key={each} value={each}>
              Last {each} days
            </option>
          ))}
        </select>
      </label>
      {activity.isLoading ? <p role="status" className="text-[11.5px] text-faint">Loading…</p> : null}
      {activity.error ? <p role="alert" className="font-mono text-[11px] text-err">{activity.error.message}</p> : null}
      {activity.data ? <ActivityTables activity={activity.data} /> : null}
    </div>
  );
}

/** The three tables: in flight, launches per plugin, and launches per person. */
function ActivityTables({ activity }: { activity: ActivityData }) {
  const names = usePersonNames(
    activity.pluginUseByUser.flatMap((row) => (row.userId === null ? [] : [row.userId])),
  );
  return (
    <>
      <Section label="In flight" title="In flight now">
        <Table label="In flight" head={["Source", "Name", "Status", "Count"]}>
          {activity.inFlight.length === 0 ? <EmptyRow span={4}>Nothing is running.</EmptyRow> : null}
          {activity.inFlight.map((row) => (
            <tr key={`${row.source}:${row.name}:${row.status}`} className="border-t border-border">
              <td className="px-3 py-2"><Chip>{row.source === "jobs" ? "job" : "plugin"}</Chip></td>
              <td className="px-3 py-2 font-mono">{row.name}</td>
              <td className="px-3 py-2">{row.status}</td>
              <td className="px-3 py-2 text-right tabular-nums">{row.count}</td>
            </tr>
          ))}
        </Table>
      </Section>
      <Section label="Plugins" title="Plugin launches">
        <Table label="Plugins" head={["Plugin", "Launches", "People"]}>
          {activity.pluginUse.length === 0 ? <EmptyRow span={3}>No plugin was launched in this window.</EmptyRow> : null}
          {activity.pluginUse.map((row) => (
            <tr key={row.plugin} className="border-t border-border">
              <td className="px-3 py-2 font-mono">{row.plugin}</td>
              <td className="px-3 py-2 text-right tabular-nums">{row.launches}</td>
              <td className="px-3 py-2 text-right tabular-nums">{row.users}</td>
            </tr>
          ))}
        </Table>
      </Section>
      <Section label="Plugins by person" title="Plugin launches by person">
        <Table label="Plugins by person" head={["Plugin", "Person", "Launches"]}>
          {activity.pluginUseByUser.length === 0 ? <EmptyRow span={3}>No plugin was launched in this window.</EmptyRow> : null}
          {activity.pluginUseByUser.map((row) => (
            <tr key={`${row.plugin}:${row.userId}`} className="border-t border-border">
              <td className="px-3 py-2 font-mono">{row.plugin}</td>
              <td className="px-3 py-2">
                {row.userId === null ? (
                  <span className="text-faint">Deleted account</span>
                ) : (
                  <PersonName person={names.data?.get(row.userId)} settled={!names.isPending} />
                )}
              </td>
              <td className="px-3 py-2 text-right tabular-nums">{row.launches}</td>
            </tr>
          ))}
        </Table>
      </Section>
    </>
  );
}

/** A titled block of the section. */
function Section({ label, title, children }: { label: string; title: string; children: React.ReactNode }) {
  return (
    <section aria-label={label} className="space-y-2">
      <h2 className="text-[13.5px] font-semibold text-text">{title}</h2>
      {children}
    </section>
  );
}

/** The columns that hold counts, read right-aligned. */
const NUMERIC = new Set(["Count", "Launches", "People"]);

/** A card table; count columns align right. */
function Table({ label, head, children }: { label: string; head: readonly string[]; children: React.ReactNode }) {
  return (
    <div className="surface-card overflow-x-auto">
      <table aria-label={label} className="w-full text-left text-[12px]">
        <thead className="text-[10.5px] uppercase tracking-wide text-faint">
          <tr>
            {head.map((name) => (
              <th key={name} className={NUMERIC.has(name) ? "px-3 py-2 text-right font-medium" : "px-3 py-2 font-medium"}>
                {name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}

/** A table's one row when it has nothing to list. */
function EmptyRow({ span, children }: { span: number; children: React.ReactNode }) {
  return (
    <tr>
      <td colSpan={span} className="px-3 py-3 text-[11.5px] text-faint">
        {children}
      </td>
    </tr>
  );
}
