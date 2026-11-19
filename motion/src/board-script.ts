import type { CampaignTask } from "@/data/campaigns-client";
import { boardScore, boardTilesAt, CONTRIBUTORS, type BoardTimes } from "./board-state";
import { recordedTaskTotal, recordedTiles } from "./fixture";

export { boardScore, boardTilesAt, CONTRIBUTORS, type BoardTimes };

/** The recorded RandomBench board at *frame*: open, pledged by band, running at fire, then finished. */
export function boardAt(frame: number, times: BoardTimes): CampaignTask[] {
  return boardTilesAt(recordedTiles, recordedTaskTotal, frame, times);
}
