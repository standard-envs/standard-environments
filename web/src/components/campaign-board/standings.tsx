"use client";

import { ArrowDown, ArrowUp } from "lucide-react";
import { useState, type ReactNode } from "react";

import { FourRowScroll } from "@/components/four-row-scroll";
import type { CampaignComparisonRow } from "@/data/campaigns-client";
import { campaignSetupLine } from "@/lib/campaign-copy";
import type { CampaignStanding } from "@/lib/campaign-standing";
import { cn } from "@/lib/utils";
import { effortLabel } from "@/lib/effort-label";

/** Rows a standings table shows before it scrolls inside its box. */
const VISIBLE_ROWS = 5;

/** *place* as a word people say: 1st, 2nd, 3rd, 11th. */
export function placeLabel(place: number): string {
  const teens = place % 100 >= 11 && place % 100 <= 13;
  return `${place}${(!teens && ["th", "st", "nd", "rd"][place % 10]) || "th"}`;
}

/** A run group's whole setup as one line, shown on hover. */
function runSetup(run: CampaignComparisonRow): string {
  return campaignSetupLine({ ...run, reasoningEffort: effortLabel(run), provider: run.modelProvider, model: run.modelName });
}

/** The model a run group ran, the one name its row shows. Owner's call (2026-11-10):
 *  rows name only the model, and `runSetup` tells two setups of one model apart on hover. */
function runModel(run: CampaignComparisonRow): string {
  return `${run.modelProvider}/${run.modelName}`;
}

/** *value* to two places with its sign, rounding halves away from zero alike on both
 *  sides, and no sign once it rounds to zero. */
function signed(value: number): string {
  const shown = value.toFixed(2);
  if (Number(shown) === 0) return "0.00";
  return value > 0 ? `+${shown}` : shown;
}

/** The team's move on the ladder since the last tile landed. */
function LadderMove({ change }: { change: number }) {
  if (change === 0) return null;
  const Arrow = change > 0 ? ArrowUp : ArrowDown;
  return (
    <span className="ml-2 inline-flex items-center gap-0.5 text-[11px] text-muted">
      <Arrow aria-hidden className="size-3" />
      <span className="sr-only">{change > 0 ? "up " : "down "}</span>
      {Math.abs(change)}
    </span>
  );
}

/** One column of a standings table; a numeric one aligns right. */
interface Column {
  readonly label: string;
  readonly numeric?: boolean;
}

/** A small table that scrolls inside its box after five rows, its header kept in view. */
function StandingsTable({ label, columns, children }: { label: string; columns: readonly Column[]; children: ReactNode }) {
  return (
    <FourRowScroll label={label} rows={VISIBLE_ROWS}>
      <table className="w-full text-left font-mono text-[11px]">
        <thead className="sticky top-0 z-10 bg-panel text-[10.5px] text-faint">
          <tr>
            {columns.map(({ label: column, numeric }) => (
              <th key={column} className={cn("whitespace-nowrap py-1 pr-3 font-medium", numeric && "text-right")}>{column}</th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </FourRowScroll>
  );
}

/** The team against the benchmark's other run groups; provisional until it completes. */
export function CampaignStandings({
  standing,
  provisional,
  loading,
  building,
  children,
}: {
  standing: CampaignStanding<CampaignComparisonRow>;
  provisional: boolean;
  loading: boolean;
  building: boolean;
  /** Notes about the comparison, shown under the tables. */
  children?: ReactNode;
}) {
  const [seen, setSeen] = useState({ position: standing.position, change: 0 });
  if (seen.position !== standing.position) {
    setSeen({
      position: standing.position,
      change: seen.position !== null && standing.position !== null ? seen.position - standing.position : 0,
    });
  }
  const { position, outOf, finished, ladder, short } = standing;
  let message: { text: string; className: string; role?: "status" } | undefined;
  if (building) {
    message = { text: "Building", className: "text-warn", role: "status" };
  } else if (finished === 0) {
    message = { text: "The ladder starts with the first finished task.", className: "text-faint" };
  } else if (loading) {
    message = { text: "loading…", className: "text-faint" };
  }
  return (
    <section aria-label="Standings" className="flex flex-col gap-3 rounded-lg border border-border-soft bg-panel p-4">
      <h2 className="section-label">Standings{provisional ? " · provisional" : ""}</h2>
      {message ? (
        <p role={message.role} className={cn("font-mono text-[11.5px]", message.className)}>{message.text}</p>
      ) : (
        <>
          {position !== null ? (
            <div className="flex flex-col gap-2">
              <p className="font-mono text-[12px] text-text">
                {placeLabel(position)} of {outOf} on these {finished} tasks
                <LadderMove change={seen.change} />
              </p>
              <StandingsTable label="Ranked run groups" columns={[{ label: "#" }, { label: "Model" }, { label: "Mean", numeric: true }]}>
                {ladder.map((rung) => (
                  <tr
                    key={rung.run?.configDigest ?? "team"}
                    aria-current={rung.run === null ? "true" : undefined}
                    className={cn(
                      "border-t border-border-soft motion-safe:transition-colors",
                      rung.run === null ? "bg-accent-dim text-text" : "text-muted",
                    )}
                  >
                    <td className="py-1 pr-3 tabular-nums">{rung.position}</td>
                    <td className="w-full py-1 pr-3 [overflow-wrap:anywhere]" title={rung.run ? runSetup(rung.run) : undefined}>
                      {rung.run ? runModel(rung.run) : "This campaign"}
                    </td>
                    <td className="py-1 pr-3 text-right tabular-nums">{rung.score.toFixed(2)}</td>
                  </tr>
                ))}
              </StandingsTable>
            </div>
          ) : (
            <p className="font-mono text-[11.5px] text-muted">
              Not ranked yet: no other run group has finished all {finished} of these tasks.
            </p>
          )}
          {short.length > 0 ? (
            <div className="flex flex-col gap-2">
              <p className="font-mono text-[11px] text-muted">
                Difference is this campaign&apos;s mean minus theirs on the tasks both finished. Above zero, this
                campaign leads.
              </p>
              <StandingsTable label="Run groups on shared tasks" columns={[{ label: "Model" }, { label: "Difference", numeric: true }, { label: "Shared tasks", numeric: true }]}>
                {short.map((row) => (
                  <tr key={row.run.configDigest} className="border-t border-border-soft text-muted">
                    <td className="w-full py-1 pr-3 [overflow-wrap:anywhere]" title={runSetup(row.run)}>{runModel(row.run)}</td>
                    <td className="py-1 pr-3 text-right tabular-nums">
                      {signed(row.difference)}
                    </td>
                    <td className="whitespace-nowrap py-1 pr-3 text-right tabular-nums">{row.shared}</td>
                  </tr>
                ))}
              </StandingsTable>
            </div>
          ) : null}
        </>
      )}
      {children}
    </section>
  );
}
