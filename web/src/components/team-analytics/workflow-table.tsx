import type { ReactNode } from "react";
import type { BenchmarkLeaderboardRow } from "@/data/custom-benchmark-leaderboard";
import type { DatasetLeaderboardRow } from "@/data/dataset-client";
import { groupCompetitors, type CompetitorRow } from "@/lib/leaderboard-facets";

/** Point shared workflow controls at the existing ranked comparison DTO. */
export function comparisonCompetitor(row: BenchmarkLeaderboardRow): CompetitorRow {
  return { ...row, id: row.configuration_id, competitor_kind: row.competitor_kind ?? "single" };
}

/** Point shared workflow controls at a completed dataset round. */
export function roundCompetitor(row: DatasetLeaderboardRow): CompetitorRow {
  return { id: row.configuration.digest, rank: row.rank ?? null, competitor_kind: row.competitorKind ?? "single",
    team: row.team, step_scores: row.stepScores, score: row.score };
}

/** Show a selected step's score when recorded on this row. */
export function stepScore(scores: CompetitorRow["step_scores"], step: string) {
  return (scores && Object.hasOwn(scores, step) ? scores[step] : null)?.toFixed(4) ?? "—";
}

/** Render group headers for loaded rows while retaining their displayed order and original rank. */
export function WorkflowTableRows<T>({ rows, competitor, render, groupBy, step, columnCount, total }: {
  rows: readonly T[]; competitor: (row: T) => CompetitorRow; render: (row: T, index: number) => ReactNode;
  groupBy?: string; step?: string; columnCount: number; total?: number;
}) {
  if (!groupBy) return <tbody>{rows.map(render)}</tbody>;
  const candidates = rows.map((row, index) => ({ ...competitor(row), row, index }));
  const groups = groupCompetitors(candidates, groupBy, step, true);
  const covered = new Set(groups.flatMap((group) => group.rows.map((row) => row.index)));
  const remaining = candidates.filter((row) => !covered.has(row.index));
  const pageOnly = total !== undefined && total > rows.length;
  return <>
    {groups.map((group) => {
      const lineups = new Set(group.rows.map((row) => row.team?.label || row.id)).size;
      return <tbody key={group.key}>
        <tr className="border-t border-border-soft bg-elev text-muted"><th scope="rowgroup" colSpan={columnCount} className="p-2">
          {group.key === "unscored" && groupBy === "score_bucket" ? "Unscored" : group.key}
          {` · ${lineups} ${lineups === 1 ? "lineup" : "lineups"}${pageOnly ? " on this page" : ""}`}
        </th></tr>
        {group.rows.sort((a, b) => a.index - b.index).map(({ row, index }) => render(row, index))}
      </tbody>;
    })}
    {remaining.length > 0 && <tbody>
      {groups.length > 0 && <tr className="border-t border-border-soft bg-elev text-muted"><th scope="rowgroup" colSpan={columnCount} className="p-2">Ungrouped</th></tr>}
      {remaining.map(({ row, index }) => render(row, index))}
    </tbody>}
  </>;
}
