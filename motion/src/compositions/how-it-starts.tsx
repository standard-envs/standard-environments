import { AbsoluteFill, interpolate, Sequence, useCurrentFrame } from "remotion";
import { CampaignPledgeProgress, CampaignScoreboard } from "@/components/campaign-board/scoreboard";
import { CampaignTaskGrid } from "@/components/campaign-board/task-grid";
import { campaignStanding } from "@/lib/campaign-standing";
import { recordedTaskTotal } from "../fixture";
import { boardAt, type BoardTimes } from "../board-script";
import { BeatLabel } from "../parts/label";
import { SetupBand } from "../parts/setup-band";
import { Shot } from "../parts/shot";

/** Beat boundaries in frames at 30 fps; the whole piece is 30 seconds. */
const BEAT = { open: [0, 75], hook: [75, 165], create: [165, 300], round: [300, 375], setup: [375, 450], split: [450, 585], run: [585, 735], trace: [735, 820], results: [820, 900] } as const;

/** The board keeps the app's own layout at this width and is scaled up to fill the frame. */
const BOARD_WIDTH = 760;
const BOARD_SCALE = 1.35;

const TIMES: BoardTimes = {
  pledgeAt: /** The frame band *band* starts pledging. */ (band) => (band < 4 ? 465 + band * 28 : 600),
  pledgeFrames: 26,
  fireAt: 640,
  finishFrom: 650,
  finishFrames: 80,
};

/** The real board at the piece's own frame, with the pledge bar until the fire and the score after it. */
function Board({ from, dim = false }: { from: number; dim?: boolean }) {
  const frame = useCurrentFrame() + from;
  const tiles = boardAt(frame, TIMES);
  const fired = frame >= TIMES.fireAt;
  // Review (da059ce05, standing.finished vs state count), shown invalid: matches campaign-board.tsx:238-239,
  // and all 324 finished fixture rows carry numeric rewards (verified in board-state.test.mts).
  const standing = campaignStanding(tiles, []);
  const zoom = interpolate(frame, [BEAT.split[0], BEAT.run[1]], [1, 1.04], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  return (
    <div className="absolute left-1/2 top-6 space-y-4" style={{ width: BOARD_WIDTH, opacity: dim ? 0.14 : 1, transform: `translateX(-50%) scale(${BOARD_SCALE * zoom})`, transformOrigin: "50% 0%" }}>
      {fired ? (
        <CampaignScoreboard score={standing.score} finished={standing.finished} running={tiles.filter(/** Keep running tiles. */ (tile) => tile.state === "running").length} taskTotal={recordedTaskTotal} provisional />
      ) : (
        <CampaignPledgeProgress pledged={tiles.filter(/** Keep pledged tiles. */ (tile) => tile.state !== "open").length} taskTotal={recordedTaskTotal} />
      )}
      <div className="rounded-lg border border-border bg-panel p-4">
        <CampaignTaskGrid taskTotal={recordedTaskTotal} tiles={tiles} range={null} filling={!fired} />
      </div>
    </div>
  );
}

/** A centred statement over the dimmed board, rising in. */
function Statement({ eyebrow, line, sub }: { eyebrow: string; line: string; sub?: string }) {
  const frame = useCurrentFrame();
  const shown = interpolate(frame, [4, 20], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  const subShown = interpolate(frame, [22, 36], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  return (
    <AbsoluteFill className="bg-bg">
      <Board from={BEAT.results[1]} dim />
      <div className="absolute inset-0 flex flex-col items-center justify-center px-24 text-center">
        <p className="font-mono text-[12px] uppercase tracking-[0.24em] text-accent" style={{ opacity: shown }}>{eyebrow}</p>
        <h1 className="mt-3 text-[50px] font-semibold leading-tight text-text" style={{ opacity: shown, transform: `translateY(${(1 - shown) * 14}px)` }}>{line}</h1>
        {sub ? <p className="mt-5 text-[22px] text-muted" style={{ opacity: subShown }}>{sub}</p> : null}
      </div>
    </AbsoluteFill>
  );
}

/** Thirty seconds on RandomBench: why open, starting one, any setup, running as a team, the results. */
export function HowItStarts() {
  const span = /** A beat's [start, end) frames as a Sequence's timing. */ (beat: readonly [number, number]) => ({ from: beat[0], durationInFrames: beat[1] - beat[0] });
  return (
    <AbsoluteFill className="bg-bg text-text">
      <Sequence {...span(BEAT.open)}><Statement eyebrow="Benchmarks" line="Most benchmark scores are a number you can't look inside." /></Sequence>
      <Sequence {...span(BEAT.hook)}><Statement eyebrow="Campaigns" line="Benchmark a model as a team." sub="Split the cost. See every task and every trace." /></Sequence>
      <Sequence {...span(BEAT.create)}>
        <Shot name="create" zoomTo={1.3} />
        <BeatLabel step="01" eyebrow="Start" line="Pick RandomBench and a slice of it." />
      </Sequence>
      <Sequence {...span(BEAT.round)}>
        <Shot name="round" zoomTo={1.35} />
        <BeatLabel step="01" eyebrow="Start" line="Or finish a round someone started." />
      </Sequence>
      <Sequence {...span(BEAT.setup)}>
        <SetupBand />
        <BeatLabel step="02" eyebrow="Any setup" line="Any model, any harness, any version." />
      </Sequence>
      <Sequence {...span(BEAT.split)}>
        <Board from={BEAT.split[0]} />
        <BeatLabel step="03" eyebrow="Team up" line="Everyone pledges a slice on their own key." />
      </Sequence>
      <Sequence {...span(BEAT.run)}>
        <Board from={BEAT.run[0]} />
        <BeatLabel step="04" eyebrow="Run" line="It starts when every task is pledged, or right away." />
      </Sequence>
      <Sequence {...span(BEAT.trace)}>
        <Shot name="trace" zoomTo={1.08} pan={false} />
        <BeatLabel step="05" eyebrow="Open" line="Every trace, ready to download." />
      </Sequence>
      <Sequence {...span(BEAT.results)}>
        <Shot name="results" zoomTo={1.1} pan={false} />
        <BeatLabel step="05" eyebrow="Open" line="Compare it on the leaderboard and in Analyze." />
      </Sequence>
    </AbsoluteFill>
  );
}
