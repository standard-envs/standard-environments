import { cn } from "@/lib/utils";

/** The share of a benchmark that lights a tick as it passes. */
const TICKS = [25, 50, 75, 100] as const;

/** The team's headline: its score, how far it has come, and what is running now. */
export function CampaignScoreboard({
  score,
  finished,
  running,
  taskTotal,
  provisional,
}: {
  score: number | null;
  finished: number;
  running: number;
  taskTotal: number;
  provisional: boolean;
}) {
  const done = taskTotal > 0 ? (finished / taskTotal) * 100 : 0;
  return (
    <section aria-label="Scoreboard" className="rounded-lg border border-border-soft bg-panel p-4">
      <div className="flex flex-wrap items-end gap-x-8 gap-y-2">
        <p className="flex items-baseline gap-2">
          <span className="font-mono text-[30px] font-medium leading-none text-text">
            {score === null ? "—" : score.toFixed(2)}
          </span>
          <span className="font-mono text-[11px] text-muted">team score</span>
          {provisional ? <span className="font-mono text-[11px] text-warn">provisional</span> : null}
        </p>
        <p className="font-mono text-[12px] text-muted">
          <span className="text-text">{finished}</span> of {taskTotal} finished
        </p>
        {provisional || running > 0 ? (
          <p className="font-mono text-[12px] text-muted">
            <span className="text-text">{running}</span> running now
          </p>
        ) : null}
      </div>
      <div
        role="progressbar"
        aria-label="Tasks finished"
        aria-valuemin={0}
        aria-valuemax={taskTotal}
        aria-valuenow={finished}
        className="relative mt-3 h-2 rounded-full bg-elev"
      >
        <div
          className="h-full rounded-full bg-ok motion-safe:transition-[width] motion-safe:duration-500"
          style={{ width: `${done}%` }}
        />
        {TICKS.map((tick) => (
          <span
            key={tick}
            data-reached={done >= tick}
            className={cn(
              "absolute top-1/2 h-3.5 w-px -translate-y-1/2",
              done >= tick ? "bg-ok" : "bg-border",
            )}
            style={{ left: `${tick}%` }}
          />
        ))}
      </div>
    </section>
  );
}
