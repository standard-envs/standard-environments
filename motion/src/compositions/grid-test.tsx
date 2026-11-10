import { AbsoluteFill, interpolate, useCurrentFrame } from "remotion";
import { CampaignPledgeProgress } from "@/components/campaign-board/scoreboard";
import { CampaignTaskGrid } from "@/components/campaign-board/task-grid";
import type { CampaignTask } from "@/data/campaigns-client";
import { recordedTaskTotal, recordedTiles } from "../fixture";

const CARRY_START = 24;
const CARRY_FRAMES = 120;
const PLEDGE_START = 156;
const PLEDGE_STEP = 10;
const CAPTION_START = 210;

/** A tile as it stood before anyone held it. */
function asOpen(tile: CampaignTask): CampaignTask {
  return { ...tile, state: "open", contributorRef: null, contributorLabel: null, jobId: null, trialId: null, reward: null, finishedAt: null };
}

/** Each tile at this frame: carried tiles sweep in finished, then the pledges land one by one. */
function tilesAt(frame: number): CampaignTask[] {
  const claimed = recordedTiles.filter((tile) => tile.state === "claimed");
  return recordedTiles.map((tile) => {
    if (tile.state === "finished") {
      return frame >= CARRY_START + (tile.ordinal / recordedTaskTotal) * CARRY_FRAMES ? tile : asOpen(tile);
    }
    if (tile.state === "claimed") {
      return frame >= PLEDGE_START + claimed.indexOf(tile) * PLEDGE_STEP ? tile : asOpen(tile);
    }
    return tile;
  });
}

/** Ten seconds of the real filling board: a converted round's tasks carry in, then the pledges land. */
export function GridTest() {
  const frame = useCurrentFrame();
  const tiles = tilesAt(frame);
  const pledged = tiles.filter((tile) => tile.state !== "open").length;
  const title = interpolate(frame, [0, 18], [0, 1], { extrapolateRight: "clamp" });
  const caption = interpolate(frame, [CAPTION_START, CAPTION_START + 15], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  const zoom = interpolate(frame, [0, 300], [1, 1.06]);
  return (
    <AbsoluteFill className="bg-bg text-text">
      <div className="px-14 pt-10" style={{ opacity: title, transform: `translateY(${(1 - title) * 12}px)` }}>
        <p className="font-mono text-[11px] uppercase tracking-[0.2em] text-accent">Convert to Campaign</p>
        <h1 className="mt-2 text-[40px] font-semibold leading-tight">A round becomes a campaign</h1>
        <p className="mt-1 font-mono text-[12px] text-muted">RandomBench · antigravity/gemini-3.8-flash · antigravity-cli 1.4.12 · high</p>
      </div>
      <div className="mx-14 mt-6 space-y-4" style={{ transform: `scale(${zoom})`, transformOrigin: "50% 0%" }}>
        <CampaignPledgeProgress pledged={pledged} taskTotal={recordedTaskTotal} />
        <div className="rounded-lg border border-border bg-panel p-4">
          <CampaignTaskGrid taskTotal={recordedTaskTotal} tiles={tiles} range={null} filling />
        </div>
      </div>
      <p className="absolute bottom-8 left-14 border-l-2 border-accent pl-3 text-[18px]" style={{ opacity: caption }}>
        The round&apos;s scored tasks carry in finished. <span className="text-accent">You pledge the rest.</span>
      </p>
    </AbsoluteFill>
  );
}
