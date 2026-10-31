"use client";

import { ArrowDown, ArrowUp } from "lucide-react";
import { useState } from "react";

import type { CampaignComparisonRow } from "@/data/campaigns-client";
import { campaignSetupLine } from "@/lib/campaign-copy";
import type { CampaignStanding } from "@/lib/campaign-standing";
import { cn } from "@/lib/utils";

/** *place* as a word people say: 1st, 2nd, 3rd, 11th. */
export function placeLabel(place: number): string {
  const teens = place % 100 >= 11 && place % 100 <= 13;
  return `${place}${(!teens && ["th", "st", "nd", "rd"][place % 10]) || "th"}`;
}

/** A run group's setup as one line. */
function runName(run: CampaignComparisonRow): string {
  return campaignSetupLine({ ...run, provider: run.modelProvider, model: run.modelName });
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

/** The team against the benchmark's other run groups; provisional until it completes. */
export function CampaignStandings({
  standing,
  provisional,
  loading,
}: {
  standing: CampaignStanding<CampaignComparisonRow>;
  provisional: boolean;
  loading: boolean;
}) {
  const [seen, setSeen] = useState({ position: standing.position, change: 0 });
  if (seen.position !== standing.position) {
    setSeen({
      position: standing.position,
      change: seen.position !== null && standing.position !== null ? seen.position - standing.position : 0,
    });
  }
  const { position, outOf, finished, ladder, short } = standing;
  return (
    <section aria-label="Standings" className="rounded-lg border border-border-soft bg-panel p-4">
      <h2 className="section-label mb-2">Standings{provisional ? " · provisional" : ""}</h2>
      {finished === 0 ? (
        <p className="font-mono text-[11.5px] text-faint">The ladder starts with the first finished task.</p>
      ) : loading ? (
        <p className="font-mono text-[11.5px] text-faint">loading…</p>
      ) : standing.score === null ? (
        <p className="font-mono text-[11.5px] text-muted">Execution integrity is technical evidence and has no quality standing.</p>
      ) : position === null ? (
        <p className="font-mono text-[11.5px] text-muted">
          No other run group covers these {finished} tasks yet.
        </p>
      ) : (
        <p className="font-mono text-[12px] text-text">
          {placeLabel(position)} of {outOf} on these {finished} tasks
          <LadderMove change={seen.change} />
        </p>
      )}
      {position !== null ? (
        <ol className="mt-3 flex flex-col gap-1">
          {ladder.map((rung) => (
            <li
              key={rung.run?.configDigest ?? "team"}
              aria-current={rung.run === null ? "true" : undefined}
              className={cn(
                "flex items-baseline justify-between gap-3 rounded px-2 py-1 font-mono text-[11px] motion-safe:transition-colors",
                rung.run === null ? "bg-accent-dim text-text" : "text-muted",
              )}
            >
              <span className="min-w-0 truncate" title={rung.run ? runName(rung.run) : undefined}>
                {rung.position}. {rung.run ? runName(rung.run) : "This campaign"}
              </span>
              <span className="shrink-0">{rung.score.toFixed(2)}</span>
            </li>
          ))}
        </ol>
      ) : null}
      {short.length > 0 ? (
        <ul className="mt-3 flex flex-col gap-1 border-t border-border-soft pt-2">
          {short.map((row) => (
            <li key={row.run.configDigest} className="flex items-baseline justify-between gap-3 font-mono text-[11px] text-faint">
              <span className="min-w-0 truncate" title={runName(row.run)}>{runName(row.run)}</span>
              <span className="shrink-0">
                {row.difference >= 0 ? "+" : ""}{row.difference.toFixed(2)} on {row.shared} shared tasks
              </span>
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
