import { Chip } from "@/components/ui/chip";
import {
  ACTOR_MEASURES,
  classifySeatScoreAggregate,
  type ActorMeasureGroup,
  type ActorStats,
  type SeatScoreDisplay,
  type SeatScoreFields,
} from "@/data/analyze-team";
import { fmt } from "./board-model";

const GROUPS = Object.keys(ACTOR_MEASURES) as ActorMeasureGroup[];
const LIFECYCLE_LABELS = {
  completed: "Completed", unassigned: "Unassigned", startup_failed: "Startup failed",
  errored: "Errored", timed_out: "Timed out", unknown: "Unknown lifecycle",
} as const;
const SHELL_MIX = new Set(["read", "search", "run"]);
export const workflowSelect = "max-w-full rounded border border-field-border bg-panel px-2 py-1 text-sm text-accent";

/** A metric family shared by the seat, role and step tables. */
export function MetricGroup({ group, choose }: { group: ActorMeasureGroup; choose: (value: ActorMeasureGroup) => void }) {
  return <label className="inline-flex flex-wrap items-center gap-2 text-sm">Measures
    <select className={workflowSelect} value={group} onChange={(event) => choose(event.target.value as ActorMeasureGroup)}>
      {GROUPS.map((name) => <option key={name}>{name}</option>)}
    </select>
  </label>;
}

/** Format the registry's values, preserving the sign and units on paired deltas. */
export function workflowValue(unit: string, value: number | null | undefined) {
  if (value == null) return "–";
  if (unit === "integer") return value.toLocaleString();
  return value < 0 && ["usd", "seconds", "milliseconds"].includes(unit) ? `−${fmt(unit, -value)}` : fmt(unit, value);
}

/** The available columns for a family, in registry order and with their stored values. */
export function measureColumns(rows: readonly ActorStats[], group: ActorMeasureGroup, mixedHarnesses = false) {
  const base = Object.entries(ACTOR_MEASURES[group]) as [keyof ActorStats, readonly [string, string]][];
  const columns = base.flatMap(([key, [label, unit]]) =>
    (mixedHarnesses && key === "read_edit_ratio") || !rows.some((row) => typeof row[key] === "number")
      ? [] : [{ label, value: (row: ActorStats) => workflowValue(unit, row[key] as number | undefined) }]);
  if (group === "Outcomes and assignment" && rows.some((row) => row.lifecycle)) {
    for (const key of Object.keys(LIFECYCLE_LABELS) as (keyof typeof LIFECYCLE_LABELS)[]) {
      columns.push({ label: LIFECYCLE_LABELS[key], value: (row) => workflowValue("integer", row.lifecycle?.[key]) });
    }
    columns.push({ label: "Seat failure rate", value: (row) => {
      const status = row.lifecycle;
      return workflowValue("percent", status && row.seat_trials ? (status.startup_failed + status.errored + status.timed_out) / row.seat_trials : undefined);
    } });
  }
  if (group === "Behaviour") {
    const kinds = new Set(rows.flatMap((row) => Object.keys(row.tool_mix ?? {})));
    for (const kind of kinds) if (!mixedHarnesses || !SHELL_MIX.has(kind)) {
      columns.push({ label: `Tool mix · ${kind}`, value: (row) => workflowValue("percent", row.tool_mix?.[kind]) });
    }
  }
  return columns;
}

/** Format non-zero coverage counts so mixed not-used/unknown/conflict rows stay visible. */
function seatScoreCoverageParts(display: SeatScoreDisplay): string[] {
  const parts: string[] = [];
  if (display.gradedCount > 0) parts.push(`${display.gradedCount.toLocaleString()} graded`);
  if (display.usedUngradedCount > 0) parts.push(`${display.usedUngradedCount.toLocaleString()} ungraded`);
  if (display.notUsedCount > 0) parts.push(`${display.notUsedCount.toLocaleString()} not used`);
  if (display.unknownCount > 0) parts.push(`${display.unknownCount.toLocaleString()} unknown`);
  if (display.conflictCount > 0) parts.push(`${display.conflictCount.toLocaleString()} conflict`);
  return parts;
}

/** Render an aggregated seat score using the exact not-used vs 0.00 vs Ungraded precedence. */
export function SeatScoreCell({ fields }: { fields: SeatScoreFields }) {
  const display = classifySeatScoreAggregate(fields);
  if (display.kind === "not_used") {
    return <Chip tone="neutral">not used</Chip>;
  }
  const coverage = seatScoreCoverageParts(display);
  if (display.kind === "scored" && display.score !== null) {
    return <span className="inline-flex flex-wrap items-center gap-1.5">
      <span className="font-mono">{fmt("fraction", display.score)}</span>
      {!!coverage.length && <span className="text-xs text-muted">{coverage.join(" · ")}</span>}
      {display.conflictCount > 0 && <Chip tone="warn">conflict</Chip>}
    </span>;
  }
  return <span className="inline-flex flex-wrap items-center gap-1.5">
    <span aria-label="Ungraded" className="text-muted">—</span>
    {!!coverage.length && <span className="text-xs text-muted">{coverage.join(" · ")}</span>}
    {display.conflictCount > 0 && <Chip tone="warn">conflict</Chip>}
  </span>;
}

/** The selected family's stored figures for one seat or step. */
export function ActorFacts({ row, group }: { row: ActorStats; group: ActorMeasureGroup }) {
  const columns = measureColumns([row], group);
  return columns.length ? <dl className="grid grid-cols-[repeat(auto-fit,minmax(9rem,1fr))] gap-2">
    {columns.map(({ label, value }) => <div key={label} className="rounded border border-border-soft px-3 py-2">
      <dt className="text-xs text-muted">{label}</dt><dd className="font-mono text-sm">{value(row)}</dd>
    </div>)}
  </dl> : <p role="status" className="text-sm text-muted">No recorded measures in this group.</p>;
}
