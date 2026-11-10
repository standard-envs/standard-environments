import { AbsoluteFill, interpolate, Sequence, useCurrentFrame } from "remotion";
import { CampaignPledgeProgress, CampaignScoreboard } from "@/components/campaign-board/scoreboard";
import { CampaignTaskGrid } from "@/components/campaign-board/task-grid";
import { recordedTaskTotal } from "../fixture";
import { boardAt, type BoardTimes } from "../board-script";
import { BeatLabel } from "../parts/label";
import { Shot } from "../parts/shot";

/** Beat boundaries in frames at 30 fps; the whole piece is 30 seconds. */
const BEAT = { hook: [0, 120], split: [120, 300], library: [300, 380], community: [380, 460], round: [460, 540], run: [540, 750], results: [750, 900] } as const;

/** The board keeps the app's own layout at this width and is scaled up to fill the frame. */
const BOARD_WIDTH = 760;
const BOARD_SCALE = 1.35;

const TIMES: BoardTimes = {
  pledgeAt: (band) => (band < 4 ? 140 + band * 34 : 556),
  pledgeFrames: 30,
  fireAt: 600,
  finishFrom: 612,
  finishFrames: 110,
};

/** The real board at the piece's own frame, with the pledge bar until the fire and the score after it. */
function Board({ from, dim = false }: { from: number; dim?: boolean }) {
  const frame = useCurrentFrame() + from;
  const tiles = boardAt(frame, TIMES);
  const fired = frame >= TIMES.fireAt;
  const finished = tiles.filter((tile) => tile.state === "finished");
  const score = finished.length > 0 ? finished.reduce((sum, tile) => sum + (tile.reward ?? 0), 0) / finished.length : null;
  const zoom = interpolate(frame, [BEAT.split[0], BEAT.run[1]], [1, 1.04], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  return (
    <div className="absolute left-1/2 top-6 space-y-4" style={{ width: BOARD_WIDTH, opacity: dim ? 0.14 : 1, transform: `translateX(-50%) scale(${BOARD_SCALE * zoom})`, transformOrigin: "50% 0%" }}>
      {fired ? (
        <CampaignScoreboard score={score} finished={finished.length} running={tiles.filter((tile) => tile.state === "running").length} taskTotal={recordedTaskTotal} provisional />
      ) : (
        <CampaignPledgeProgress pledged={tiles.filter((tile) => tile.state !== "open").length} taskTotal={recordedTaskTotal} />
      )}
      <div className="rounded-lg border border-border bg-panel p-4">
        <CampaignTaskGrid taskTotal={recordedTaskTotal} tiles={tiles} range={null} filling={!fired} />
      </div>
    </div>
  );
}

/** The opening line and the price that makes a team worth it. */
function Hook() {
  const frame = useCurrentFrame();
  const title = interpolate(frame, [6, 24], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  const chip = interpolate(frame, [40, 52], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  return (
    <AbsoluteFill className="bg-bg">
      <Board from={BEAT.results[1]} dim />
      <div className="absolute inset-0 flex flex-col items-center justify-center text-center">
        <p className="font-mono text-[12px] uppercase tracking-[0.24em] text-accent" style={{ opacity: title }}>Campaigns</p>
        <h1 className="mt-3 text-[54px] font-semibold leading-tight text-text" style={{ opacity: title, transform: `translateY(${(1 - title) * 14}px)` }}>
          Benchmark an expensive model together.
        </h1>
        <p className="mt-6 rounded-full border border-warn/60 bg-panel px-5 py-2 font-mono text-[16px] text-warn" style={{ opacity: chip, transform: `scale(${0.92 + chip * 0.08})` }}>
          Fable 5.2 · $8 in / $40 out per 1M tokens
        </p>
      </div>
    </AbsoluteFill>
  );
}

/** Thirty seconds: why a team, the ways in, running together, and the results. */
export function HowItStarts() {
  const span = (beat: readonly [number, number]) => ({ from: beat[0], durationInFrames: beat[1] - beat[0] });
  return (
    <AbsoluteFill className="bg-bg text-text">
      <Sequence {...span(BEAT.hook)}><Hook /></Sequence>
      <Sequence {...span(BEAT.split)}>
        <Board from={BEAT.split[0]} />
        <BeatLabel step="01" eyebrow="Split it" line="Split the benchmark. Split the bill." />
      </Sequence>
      <Sequence {...span(BEAT.library)}>
        <Shot name="library" zoomTo={1.25} />
        <BeatLabel step="02" eyebrow="Ways in" line="Any Library benchmark." />
      </Sequence>
      <Sequence {...span(BEAT.community)}>
        <Shot name="community" />
        <BeatLabel step="02" eyebrow="Ways in" line="Community: forks and your published sets." />
      </Sequence>
      <Sequence {...span(BEAT.round)}>
        <Shot name="round" zoomTo={1.35} />
        <BeatLabel step="02" eyebrow="Ways in" line="Or finish someone's round." />
      </Sequence>
      <Sequence {...span(BEAT.run)}>
        <Board from={BEAT.run[0]} />
        <BeatLabel step="03" eyebrow="Run together" line="Run now, or when every task is pledged." />
      </Sequence>
      <Sequence {...span(BEAT.results)}>
        <Shot name="results" zoomTo={1.3} />
        <BeatLabel step="04" eyebrow="Read it" line="Results, traces, analysis." />
      </Sequence>
    </AbsoluteFill>
  );
}
