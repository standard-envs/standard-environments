import type { CampaignTask } from "@/data/campaigns-client";
import { recordedTaskTotal, recordedTiles } from "./fixture";

/** Five contributors whose refs land far apart on the board's colour wheel (19°, 95°, 160°, 244°, 306°). */
export const CONTRIBUTORS = ["contributor-159", "contributor-16", "contributor-39", "contributor-60", "contributor-80"];
const BAND = Math.ceil(recordedTaskTotal / CONTRIBUTORS.length);

/** When each band is pledged, when every pledge fires, and when tiles finish, in frames. */
export interface BoardTimes {
  readonly pledgeAt: (band: number) => number;
  readonly pledgeFrames: number;
  readonly fireAt: number;
  readonly finishFrom: number;
  readonly finishFrames: number;
}

/** The board at a frame: open, then pledged band by band, then running at the fire, then finished in order. */
export function boardAt(frame: number, times: BoardTimes): CampaignTask[] {
  return recordedTiles.map(/** One recorded tile's state and contributor at *frame*. */ (tile) => {
    const band = Math.floor(tile.ordinal / BAND);
    const ref = CONTRIBUTORS[band];
    const label = `Contributor ${band + 1}`;
    const open: CampaignTask = { ...tile, state: "open", contributorRef: null, contributorLabel: null, jobId: null, trialId: null, reward: null, finishedAt: null };
    const pledgedAt = times.pledgeAt(band) + ((tile.ordinal % BAND) / BAND) * times.pledgeFrames;
    if (frame < pledgedAt) return open;
    const held = { ...open, contributorRef: ref, contributorLabel: label };
    if (frame < times.fireAt) return { ...held, state: "claimed" };
    const finishAt = times.finishFrom + (tile.ordinal / recordedTaskTotal) * times.finishFrames;
    if (tile.state !== "finished" || frame < finishAt) return { ...held, state: "running" };
    return { ...held, state: "finished", reward: tile.reward, trialId: tile.trialId, finishedAt: tile.finishedAt };
  });
}
