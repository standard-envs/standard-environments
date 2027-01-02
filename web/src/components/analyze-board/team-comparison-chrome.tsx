import type { KeyboardEvent } from "react";
import { TeamRosterDisclosure } from "@/components/team-analytics/team-roster-disclosure";
import type { AnalyzeTeam } from "@/data/analyze-team";
import { displayModelName } from "@/lib/self-hosted";
import { underlineTabClass } from "@/lib/tabs";
import { cn } from "@/lib/utils";

export type WorkflowView = "comparison" | "role" | "member";

/** The declared roster with the same disclosure used by the leaderboard. */
export function AnalyzeRoster({ team, label }: { team: AnalyzeTeam; label: string }) {
  return <TeamRosterDisclosure team={{
    label, launcher: team.launcher ?? undefined,
    seats: Object.entries(team.seats).map(([name, seat]) => ({
      name, role: seat.role ?? undefined, labels: seat.labels, cli: seat.cli ?? undefined,
      model: seat.model ?? undefined, reasoning: seat.reasoning ?? undefined,
      harness_version: seat.harness_version ?? undefined, drifted: seat.drifted ?? undefined,
    })),
  }} />;
}

/** Each declared seat's planned runtime, in lineup order, for chart tooltips. */
export function rosterLines(team: AnalyzeTeam | undefined): [string, string][] {
  return Object.entries(team?.seats ?? {}).map(([name, seat]) =>
    [name, [displayModelName(seat.model), seat.reasoning, seat.cli, seat.harness_version].filter(Boolean).join(" · ")]);
}

/** Seats added, removed or changed in runtime between two team lineups. */
export function changedSeats(a: AnalyzeTeam | undefined, b: AnalyzeTeam | undefined): string[] {
  if (!a || !b) return [];
  /** Compare the declared runtime fields used to distinguish lineups. */
  const identity = (seat: AnalyzeTeam["seats"][string] | undefined) =>
    seat && JSON.stringify([seat.cli ?? null, seat.model ?? null, seat.reasoning ?? null, seat.harness_version ?? null]);
  return [...new Set([...Object.keys(a.seats), ...Object.keys(b.seats)])]
    .filter((name) => identity(a.seats[name]) !== identity(b.seats[name]));
}

/** The available workflow panels and their keyboard navigation. */
export function WorkflowTabs({ active, choose, team, panel }: {
  active: WorkflowView; choose: (view: WorkflowView) => void; team: boolean; panel: string;
}) {
  const tabs: { key: WorkflowView; label: string }[] = [
    { key: "comparison", label: team ? "Team Comparison" : "Comparison" },
    ...(team ? [{ key: "role", label: "By Role / Seat Viability" } as const] : []),
    { key: "member", label: team ? "Member Breakdown" : "Step Breakdown" },
  ];
  /** Move among the panels and focus the selected tab. */
  function move(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const end = tabs.length - 1;
    const next = { ArrowLeft: (index + end) % tabs.length, ArrowRight: (index + 1) % tabs.length, Home: 0, End: end }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    choose(tabs[next].key);
    document.getElementById(`${panel}-tab-${tabs[next].key}`)?.focus();
  }
  return <div role="tablist" aria-label="Workflow analysis" className="flex flex-wrap gap-2 border-b border-border-soft">
    {tabs.map(({ key, label }, index) => <button key={key} type="button" role="tab" id={`${panel}-tab-${key}`}
      aria-controls={panel} aria-selected={active === key} tabIndex={active === key ? 0 : -1}
      className={cn("px-4 py-2 text-sm", underlineTabClass(active === key))}
      onClick={() => choose(key)} onKeyDown={(event) => move(event, index)}>{label}</button>)}
  </div>;
}
