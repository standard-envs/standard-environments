"use client";

import { useQueries } from "@tanstack/react-query";

import { groupVerdictsQuery, type ComparisonVerdict, type MeasuredVerdict } from "@/data/comparison-verdicts";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveReads } from "@/lib/live-events";

const HEADLINE: Record<MeasuredVerdict, string> = {
  improved: "Improved",
  regressed: "Regressed",
  no_change: "No detectable change",
  too_few: "Too few shared tasks",
};

/** A difference with its sign, as the interval beside it reads. */
const signed = (value: number) => `${value > 0 ? "+" : ""}${value.toFixed(3)}`;

/** The numbers behind one verdict, or the shared task count alone when there are none. */
function numbers(row: ComparisonVerdict): string {
  if (row.delta === null) return `${row.tasks} shared`;
  const span = row.ciLow !== null && row.ciHigh !== null ? ` (${signed(row.ciLow)} to ${signed(row.ciHigh)})` : "";
  const split = row.wins !== null && row.losses !== null ? ` · ${row.wins} up, ${row.losses} down` : "";
  const gap = row.verdict === "no_change" && row.mde !== null ? ` · smallest detectable gap ${row.mde.toFixed(3)}` : "";
  return `${signed(row.delta)}${span} · ${row.tasks} tasks${split}${gap}`;
}

/** Measured verdicts as lines, naming the run when a comparison has several siblings. */
export function MeasuredRows({ rows }: { rows: readonly ComparisonVerdict[] }) {
  if (!rows.length) return null;
  const siblings = new Set(rows.map((row) => row.groupId)).size;
  return <ul aria-label="Measured verdict" className="space-y-0.5 text-sm">
    {rows.map((row) => <li key={`${row.comparisonId}:${row.groupId}:${row.measure}`}>
      <span className="font-medium">{row.label}: {HEADLINE[row.verdict]}</span>
      <span className="text-muted"> · {numbers(row)}{siblings > 1 ? ` · run ${row.groupId.slice(0, 8)}` : ""}</span>
    </li>)}
  </ul>;
}

/** One run's verdict for a narrow cell: its first measure, the rest on hover. */
function RunVerdict({ rows }: { rows: readonly ComparisonVerdict[] }) {
  const [first] = rows;
  if (!first) return null;
  return <span className="text-[10.5px] text-faint" title={rows.map((row) => `${row.label}: ${HEADLINE[row.verdict]} · ${numbers(row)}`).join("\n")}>
    {first.label}: {HEADLINE[first.verdict]}
  </span>;
}

/** The verdicts of the comparisons *groupIds* sit in, each once; *only* narrows them to one run's line. */
export function ComparisonVerdicts({ groupIds, comparisonId, only }: { groupIds: readonly string[]; comparisonId?: string | null; only?: string }) {
  const { identity } = useIdentity();
  const queries = groupIds.map((groupId) => groupVerdictsQuery(identity.userId, groupId, comparisonId));
  useLiveReads(queries.map(({ queryKey }, index) => ({
    subjects: [liveSubject.runGroupVerdicts(groupIds[index])],
    queryKey,
  })));
  const results = useQueries({ queries });
  const rows = new Map(results.flatMap((result) => result.data ?? [])
    .filter((row) => !only || row.groupId === only)
    .map((row) => [`${row.comparisonId}:${row.groupId}:${row.measure}`, row] as const));
  return only ? <RunVerdict rows={[...rows.values()]} /> : <MeasuredRows rows={[...rows.values()]} />;
}
