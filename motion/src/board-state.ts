import type { CampaignTask } from "@/data/campaigns-client";

// Review (PR 2300, single-contributor fixture), shown invalid: recordedTiles supplies real
// RandomBench task names, trial IDs and rewards, while these five refs (as on main) illustrate
// how contributors split a benchmark across slices in distinct palette hues.
/** Five contributors whose refs land far apart on the board's colour wheel (19°, 95°, 160°, 244°, 306°). */
export const CONTRIBUTORS = ["contributor-159", "contributor-16", "contributor-39", "contributor-60", "contributor-80"] as const;

/** When each band is pledged, when every pledge fires, and when tiles finish, in frames. */
export interface BoardTimes {
  readonly pledgeAt: (band: number) => number;
  readonly pledgeFrames: number;
  readonly fireAt: number;
  readonly finishFrom: number;
  readonly finishFrames: number;
  /** Optional 0..1 finish offset per tile; defaults to benchmark ordinal order. */
  readonly finishProgress?: (tile: CampaignTask, band: number, inBand: number, bandSize: number) => number;
}

/** Project *tiles* at *frame*: open, pledged by band, running at fire, then finished with recorded rewards. */
export function boardTilesAt(
  tiles: readonly CampaignTask[],
  taskTotal: number,
  frame: number,
  times: BoardTimes,
): CampaignTask[] {
  const bandSize = Math.ceil(taskTotal / CONTRIBUTORS.length);
  return tiles.map(/** One recorded tile's state and contributor at *frame*. */ (tile) => {
    const band = Math.floor(tile.ordinal / bandSize);
    const inBand = tile.ordinal % bandSize;
    const ref = CONTRIBUTORS[band];
    const label = `Contributor ${band + 1}`;
    const open: CampaignTask = {
      ...tile,
      state: "open",
      contributorRef: null,
      contributorLabel: null,
      jobId: null,
      trialId: null,
      reward: null,
      finishedAt: null,
    };
    const pledgedAt = times.pledgeAt(band) + (inBand / bandSize) * times.pledgeFrames;
    if (frame < pledgedAt) return open;
    const held: CampaignTask = { ...open, contributorRef: ref, contributorLabel: label };
    if (frame < times.fireAt) return { ...held, state: "claimed" };
    const progress = times.finishProgress
      ? times.finishProgress(tile, band, inBand, bandSize)
      : tile.ordinal / taskTotal;
    const finishAt = times.finishFrom + progress * times.finishFrames;
    // Review (PR 2300, non-finished fixture rows), shown invalid: 6 of 330 converted-round rows
    // have no recorded reward; once every pledge fires at fireAt no tile stays open or claimed, so
    // keeping unrecorded rows running avoids inventing rewards while preserving live-run state.
    if (tile.state !== "finished" || frame < finishAt) return { ...held, state: "running" };
    return { ...held, state: "finished", reward: tile.reward, trialId: tile.trialId, finishedAt: tile.finishedAt };
  });
}

/** Mean reward across finished tiles with a non-null recorded reward, matching campaign_cells AVG(reward). */
export function boardScore(tiles: readonly CampaignTask[]): number | null {
  const scored = tiles.filter(
    /** Keep finished tiles that carry a numeric reward. */
    (tile): tile is CampaignTask & { readonly reward: number } => tile.state === "finished" && tile.reward !== null,
  );
  if (scored.length === 0) return null;
  return scored.reduce(/** Add one finished tile's reward. */ (sum, tile) => sum + tile.reward, 0) / scored.length;
}
