/**
 * Turn grouping for a trial timeline (ticket 140.B).
 *
 * ATIF carries no turn markers, so a turn is derived: the span from one
 * non-agent step (`system`/`user`, projected as `setup`) to the next. Inside a
 * turn, an agent step and whatever it called is one beat, and consecutive tool
 * beats collapse into a single block so a run of forty `bash` calls occupies
 * one line rather than forty.
 *
 * Pure and dependency-free on purpose: this is the thing both the recorded and
 * the live path can share, and a function that takes steps and returns a plan
 * is a function a unit test can pin without rendering anything.
 */

import type { TranscriptStep } from "@/contracts";

/** A run longer than this collapses behind its count instead of listing. */
export const TOOL_RUN_COLLAPSE_THRESHOLD = 3;

export type TurnBlock =
  | { readonly kind: "prose"; readonly step: TranscriptStep }
  | { readonly kind: "tools"; readonly steps: readonly TranscriptStep[] };

export interface TranscriptTurn {
  readonly id: string;
  /** 1-based, for the turn strip. */
  readonly index: number;
  /** The `setup` steps that opened this turn. Empty for an implicit first. */
  readonly prelude: readonly TranscriptStep[];
  readonly blocks: readonly TurnBlock[];
}

export interface TrajectoryOutline {
  readonly turns: readonly TranscriptTurn[];
  /** Raw-floor chunks, untouched: they belong to the terminal pane. */
  readonly output: readonly TranscriptStep[];
  /** False for a single-turn trajectory, which renders with no turn chrome. */
  readonly multiTurn: boolean;
}

/** Group a projected timeline into turns, beats, and the raw-floor remainder. */
export function outlineTrajectory(
  steps: readonly TranscriptStep[],
): TrajectoryOutline {
  const output = steps.filter((step) => step.kind === "output");
  const turns: TranscriptTurn[] = [];
  let prelude: TranscriptStep[] = [];
  let blocks: TurnBlock[] = [];
  let open = false;

  const close = () => {
    if (!open) return;
    const first = prelude[0] ?? firstStep(blocks);
    turns.push({
      id: `turn:${first?.id ?? turns.length}`,
      index: turns.length + 1,
      prelude,
      blocks,
    });
    prelude = [];
    blocks = [];
    open = false;
  };

  for (const step of steps) {
    if (step.kind === "output") continue;
    if (step.kind === "setup") {
      // A second setup step in a row belongs to the same prelude; one that
      // follows agent work opens the next turn.
      if (blocks.length > 0) close();
      prelude.push(step);
      open = true;
      continue;
    }
    open = true;
    const previous = blocks[blocks.length - 1];
    if (step.kind === "tool" && previous?.kind === "tools") {
      blocks[blocks.length - 1] = { kind: "tools", steps: [...previous.steps, step] };
    } else if (step.kind === "tool") {
      blocks.push({ kind: "tools", steps: [step] });
    } else {
      blocks.push({ kind: "prose", step });
    }
  }
  close();

  return { turns, output, multiTurn: turns.length > 1 };
}

function firstStep(blocks: readonly TurnBlock[]): TranscriptStep | undefined {
  const block = blocks[0];
  if (block === undefined) return undefined;
  return block.kind === "prose" ? block.step : block.steps[0];
}
