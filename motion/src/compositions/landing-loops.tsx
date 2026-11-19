import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { CampaignSetupFields, CampaignStatusChip } from "@/components/campaign-board/campaign-setup";
import { CampaignPledgeProgress, CampaignScoreboard } from "@/components/campaign-board/scoreboard";
import { CampaignTaskGrid } from "@/components/campaign-board/task-grid";
import { Button } from "@/components/ui/button";
import { WorkspaceHeader } from "@/components/workspace-header";
import { campaignBenchmarkName } from "@/lib/campaign-target";
import raw from "../../fixtures/randombench-convert-filling.raw.json";
import { boardAt, boardScore, type BoardTimes } from "../board-script";
import { recordedTaskTotal } from "../fixture";

/** Canvas is 1280x800; rendering the 1152x720 app column at ~1.11x keeps antigravity/gemini-3.8-flash whole on one line. */
const STAGE_WIDTH = 1152;
const STAGE_HEIGHT = 720;
const STAGE_SCALE = 1280 / STAGE_WIDTH;

/** Frame schedule for the 8 s (240-frame) loop: staggered band pledges, all-at-once launch, and parallel slice finishes. */
const CAMPAIGN_TIMES: BoardTimes = {
  pledgeAt: /** Frame when contributor band *band* begins pledging tasks. */ (band) => 8 + band * 15,
  pledgeFrames: 16,
  fireAt: 96,
  finishFrom: 108,
  finishFrames: 102,
  finishProgress: /** Deterministic per-slice finish offset so all five contributors score concurrently. */ (_tile, band, inBand, bandSize) =>
    ((inBand * 29 + band * 11) % bandSize) / bandSize,
};

/** Exact setup fields from the recorded RandomBench campaign so the displayed model matches the recorded rewards. */
const CAMPAIGN_SETUP = {
  benchmark: raw.campaign.benchmark,
  benchmarkOrg: raw.campaign.benchmark_org,
  datasetId: raw.campaign.dataset_id,
  customBenchmarkId: raw.campaign.custom_benchmark_id,
  provider: raw.campaign.provider,
  model: raw.campaign.model,
  harness: raw.campaign.harness,
  harnessVersion: raw.campaign.harness_version,
  reasoningEffort: raw.campaign.reasoning_effort,
} as const;

/** Render the real /campaigns/[id] top section at *atFrame* with locked section heights so nothing jumps. */
function CampaignBoardStage({ atFrame, opacity = 1 }: { readonly atFrame: number; readonly opacity?: number }) {
  const tiles = boardAt(atFrame, CAMPAIGN_TIMES);
  const filling = atFrame < CAMPAIGN_TIMES.fireAt;
  const status = filling ? "filling" : "open";
  const pledged = tiles.filter(/** Count non-open tiles. */ (tile) => tile.state !== "open").length;
  const running = tiles.filter(/** Count running tiles. */ (tile) => tile.state === "running").length;
  const finished = tiles.filter(/** Count finished tiles. */ (tile) => tile.state === "finished");
  const score = boardScore(tiles);
  // Review (PR 2300, provisional badge under UI rule 3), shown invalid: the principal requested the
  // unmodified in-app CampaignBoard, where CampaignScoreboard (scoreboard.tsx:29-38) shows provisional
  // and running-now tokens across frames 96..239 while 6 unrecorded fixture tasks stay running; UI
  // rule 3 bars author captions/caveats added around page figures, not text inside real app UI captures.
  const provisional = filling || running > 0;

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
                provisional={provisional}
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
