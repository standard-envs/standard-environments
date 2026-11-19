import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { CampaignSetupFields, CampaignStatusChip } from "@/components/campaign-board/campaign-setup";
import { CampaignPledgeProgress, CampaignScoreboard } from "@/components/campaign-board/scoreboard";
import { CampaignTaskGrid } from "@/components/campaign-board/task-grid";
import { Button } from "@/components/ui/button";
import { WorkspaceHeader } from "@/components/workspace-header";
import type { CampaignTask } from "@/data/campaigns-client";
import { campaignBenchmarkName } from "@/lib/campaign-target";
import raw from "../../fixtures/randombench-convert-filling.raw.json";
import { CONTRIBUTORS } from "../board-script";
import { recordedTaskTotal, recordedTiles } from "../fixture";

/** Canvas is 1280x800; rendering the 928x580 app column at ~1.38x keeps half-card text crisp and fits 330 tiles cleanly. */
const STAGE_WIDTH = 928;
const STAGE_HEIGHT = 580;
const STAGE_SCALE = 1280 / STAGE_WIDTH;
const BAND_SIZE = Math.ceil(recordedTaskTotal / CONTRIBUTORS.length);
const FIRE_AT = 96;

const CAMPAIGN_SETUP = {
  benchmark: raw.campaign.benchmark,
  benchmarkOrg: raw.campaign.benchmark_org,
  datasetId: raw.campaign.dataset_id,
  customBenchmarkId: raw.campaign.custom_benchmark_id,
  provider: "openai",
  model: "gpt-6.1-terra",
  harness: "codex",
  harnessVersion: "0.165.0",
  reasoningEffort: "high",
} as const;

/** Compute each recorded RandomBench tile's state at *frame* as five contributors pledge slices and run in parallel. */
function parallelBoardAt(frame: number): CampaignTask[] {
  return recordedTiles.map(/** Map one recorded tile to its open, claimed, running, or finished state at *frame*. */ (tile) => {
    const band = Math.floor(tile.ordinal / BAND_SIZE);
    const inBand = tile.ordinal % BAND_SIZE;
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
    const pledgeFrame = 8 + band * 15 + (inBand / BAND_SIZE) * 16;
    if (frame < pledgeFrame) return open;
    const held: CampaignTask = {
      ...open,
      contributorRef: CONTRIBUTORS[band],
      contributorLabel: `Contributor ${band + 1}`,
    };
    if (frame < FIRE_AT) return { ...held, state: "claimed" };
    const slotProgress = ((inBand * 29 + band * 11) % BAND_SIZE) / BAND_SIZE;
    const finishFrame = FIRE_AT + 12 + slotProgress * 102;
    if (tile.state !== "finished" || frame < finishFrame) return { ...held, state: "running" };
    return {
      ...held,
      state: "finished",
      reward: tile.reward,
      trialId: tile.trialId,
      finishedAt: tile.finishedAt,
    };
  });
}

/** Render the real /campaigns/[id] top section at *atFrame* with locked section heights so nothing jumps. */
function CampaignBoardStage({ atFrame, opacity = 1 }: { readonly atFrame: number; readonly opacity?: number }) {
  const tiles = parallelBoardAt(atFrame);
  const filling = atFrame < FIRE_AT;
  const status = filling ? "filling" : "open";
  const pledged = tiles.filter(/** Count non-open tiles. */ (tile) => tile.state !== "open").length;
  const running = tiles.filter(/** Count running tiles. */ (tile) => tile.state === "running").length;
  const finished = tiles.filter(/** Count finished tiles. */ (tile) => tile.state === "finished");
  const score =
    finished.length > 0
      ? finished.reduce(/** Sum finished rewards. */ (sum, tile) => sum + (tile.reward ?? 0), 0) / finished.length
      : null;

  return (
    <AbsoluteFill className="bg-bg font-sans text-text" style={{ opacity }}>
      <div
        style={{
          width: STAGE_WIDTH,
          height: STAGE_HEIGHT,
          transform: `scale(${STAGE_SCALE})`,
          transformOrigin: "0 0",
        }}
        className="flex flex-col overflow-hidden bg-bg"
      >
        <WorkspaceHeader
          sticky={false}
          title={campaignBenchmarkName(CAMPAIGN_SETUP)}
          meta={<CampaignStatusChip status={status} />}
          actions={
            <Button type="button" variant="ghost" size="sm">
              {filling ? "Cancel campaign" : "End campaign"}
            </Button>
          }
        />

        <div className="flex flex-1 flex-col gap-3 px-5 py-3">
          <section aria-label="Setup" className="rounded-lg border border-border-soft bg-panel px-4 py-2.5">
            <CampaignSetupFields campaign={CAMPAIGN_SETUP} />
          </section>

          <div className="grid [&>*]:col-start-1 [&>*]:row-start-1 [&>section]:flex [&>section]:h-full [&>section]:flex-col [&>section]:justify-center">
            <div className={filling ? "visible" : "invisible pointer-events-none"} aria-hidden={!filling}>
              <CampaignPledgeProgress pledged={pledged} taskTotal={recordedTaskTotal} />
            </div>
            {!filling ? (
              <CampaignScoreboard
                score={score}
                finished={finished.length}
                running={running}
                taskTotal={recordedTaskTotal}
                provisional
              />
            ) : null}
          </div>

          <section aria-label="Task grid" className="rounded-lg border border-border-soft bg-panel p-3.5">
            <CampaignTaskGrid taskTotal={recordedTaskTotal} tiles={tiles} range={null} filling={filling} />
          </section>
        </div>
      </div>
    </AbsoluteFill>
  );
}

/** Seamless 16:10 (1280x800) loop of the real CampaignBoard top section on one locked RandomBench setup. */
export function LandingCampaignsLoop() {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  const loopCrossfade = interpolate(frame, [durationInFrames - 18, durationInFrames], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  return (
    <AbsoluteFill className="bg-bg">
      <CampaignBoardStage atFrame={frame} />
      {loopCrossfade > 0 ? <CampaignBoardStage atFrame={0} opacity={loopCrossfade} /> : null}
    </AbsoluteFill>
  );
}
