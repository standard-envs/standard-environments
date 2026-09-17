/**
 * Turn grouping for a trial timeline (ticket 140.B, reshaped in 414).
 *
 * ATIF carries no turn markers, so a turn is derived: the span from one
 * non-agent step (`system`/`user`, projected as `setup`) to the next. Inside a
 * turn every row stands on its own line: a tool call, a thought, a paragraph
 * of narration, a chunk of raw output. Nothing collapses behind a count
 * (principal, 2026-09-16: "each tool call should be its own line").
 *
 * Pure and dependency-free on purpose: this is the thing both the recorded and
 * the live path can share, and a function that takes steps and returns a plan
 * is a function a unit test can pin without rendering anything.
 */

import type { TranscriptStep } from "@/contracts";

export interface TranscriptTurn {
  readonly id: string;
  /** 1-based, for the turn strip. */
  readonly index: number;
  /** The `setup` steps that opened this turn. Empty for an implicit first. */
  readonly prelude: readonly TranscriptStep[];
  /** Every other row of the turn, in timeline order. */
  readonly rows: readonly TranscriptStep[];
  /** How many of the rows are tool calls. */
  readonly toolCalls: number;
}

export interface TrajectoryOutline {
  readonly turns: readonly TranscriptTurn[];
  /** False for a single-turn trajectory, which renders with no turn chrome. */
  readonly multiTurn: boolean;
}

/** A run of raw output rows renders as one continuous text; every other row alone. */
export type RowGroup =
  | { readonly kind: "row"; readonly step: TranscriptStep }
  | { readonly kind: "output"; readonly steps: readonly TranscriptStep[] };

/** Adjacent raw chunks belong together: a poll boundary is not a line break.
 * One group grows in place, so a long run costs its length, not its square. */
export function groupRows(rows: readonly TranscriptStep[]): RowGroup[] {
  const groups: RowGroup[] = [];
  let run: TranscriptStep[] | null = null;
  for (const step of rows) {
    if (step.kind === "output") {
      if (run === null) {
        run = [step];
        groups.push({ kind: "output", steps: run });
      } else {
        run.push(step);
      }
    } else {
      run = null;
      groups.push({ kind: "row", step });
    }
  }
  return groups;
}

/** Group a projected timeline into turns; rows keep their order inside each. */
export function outlineTrajectory(
  steps: readonly TranscriptStep[],
): TrajectoryOutline {
  const turns: TranscriptTurn[] = [];
  let prelude: TranscriptStep[] = [];
  let rows: TranscriptStep[] = [];
  let open = false;

  const close = () => {
    if (!open) return;
    const first = prelude[0] ?? rows[0];
    turns.push({
      id: `turn:${first?.id ?? turns.length}`,
      index: turns.length + 1,
      prelude,
      rows,
      toolCalls: rows.filter((row) => row.kind === "tool").length,
    });
    prelude = [];
    rows = [];
    open = false;
  };

  for (const step of steps) {
    if (step.kind === "setup") {
      // A second setup step in a row belongs to the same prelude; one that
      // follows agent work opens the next turn.
      if (rows.length > 0) close();
      prelude.push(step);
      open = true;
      continue;
    }
    open = true;
    rows.push(step);
  }
  close();

  return { turns, multiTurn: turns.length > 1 };
}
