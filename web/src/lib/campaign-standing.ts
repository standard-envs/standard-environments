import type { MachineMeasure } from "./machine-measure";

/** The fewest shared tasks a difference between two run groups is shown on. */
const MIN_SHARED_TASKS = 2;

/** One task of the team's board, as the standing reads it. */
export interface StandingTile {
  readonly ordinal: number;
  readonly state: string;
  readonly reward: number | null;
  readonly machineResultRole?: MachineMeasure["role"];
}

/** One other run group: nullable quality means per benchmark ordinal. */
export interface StandingRun {
  readonly configDigest: string;
  readonly taskMeans: Readonly<Record<string, number | null>>;
}

/** One rung of the ladder; `run` is null for the team. */
export interface LadderRung<Run extends StandingRun = StandingRun> {
  readonly run: Run | null;
  readonly score: number;
  readonly position: number;
}

/** A run group missing some of the team's tasks: compared, never ranked. */
export interface ShortRun<Run extends StandingRun = StandingRun> {
  readonly run: Run;
  readonly difference: number;
  readonly shared: number;
}

/** What the scoreboard and the ladder show for one set of tiles. */
export interface CampaignStanding<Run extends StandingRun = StandingRun> {
  readonly finished: number;
  readonly score: number | null;
  /** Null while no other run group covers every finished task. */
  readonly position: number | null;
  readonly outOf: number;
  readonly ladder: readonly LadderRung<Run>[];
  readonly short: readonly ShortRun<Run>[];
}

/** The mean of *values*, which is never called empty. */
function mean(values: readonly number[]): number {
  return values.reduce((sum, value) => sum + value, 0) / values.length;
}

/** Rank the team among the run groups covering all its finished tasks, and show the rest as
 *  a difference from two shared tasks up. A pure read, so a tile update asks no server. */
export function campaignStanding<Run extends StandingRun>(
  tiles: readonly StandingTile[],
  runs: readonly Run[],
): CampaignStanding<Run> {
  const finished = tiles.flatMap((tile) =>
    tile.state === "finished" && tile.reward !== null
      ? [{ ordinal: tile.ordinal, reward: tile.reward }]
      : [],
  );
  if (tiles.some((tile) => tile.state === "finished" && tile.machineResultRole === "execution_integrity")) {
    return { finished: finished.length, score: null, position: null, outOf: 0, ladder: [], short: [] };
  }
  if (finished.length === 0) {
    return { finished: 0, score: null, position: null, outOf: 0, ladder: [], short: [] };
  }
  const score = mean(finished.map((tile) => tile.reward));
  const covering: { run: Run; score: number }[] = [];
  const short: ShortRun<Run>[] = [];
  // Review finding shown invalid: the worst real board, 7,280 finished tasks against 73 run
  // groups, took a median 11 ms per tile update (Oct 31), so this stays a plain filter.
  for (const run of runs) {
    if (finished.some((tile) => run.taskMeans[tile.ordinal] === null)) continue;
    const shared = finished.filter((tile) => run.taskMeans[tile.ordinal] !== undefined);
    if (shared.length === finished.length) {
      covering.push({ run, score: mean(shared.map((tile) => run.taskMeans[tile.ordinal]!)) });
    } else if (shared.length >= MIN_SHARED_TASKS) {
      short.push({
        run,
        shared: shared.length,
        difference:
          mean(shared.map((tile) => tile.reward)) -
          mean(shared.map((tile) => run.taskMeans[tile.ordinal]!)),
      });
    }
  }
  const rungs = [{ run: null as Run | null, score }, ...covering].sort(
    (a, b) => b.score - a.score || Number(a.run !== null) - Number(b.run !== null),
  );
  // Review finding shown invalid: the busiest benchmark holds 73 run groups (Oct 31), so
  // this pass stays a few thousand comparisons per tile update.
  const ladder = rungs.map((rung) => ({
    ...rung,
    position: 1 + rungs.filter((other) => other.score > rung.score).length,
  }));
  return {
    finished: finished.length,
    score,
    position: covering.length > 0 ? ladder.find((rung) => rung.run === null)!.position : null,
    outOf: ladder.length,
    ladder,
    short: short.sort((a, b) => b.shared - a.shared),
  };
}
