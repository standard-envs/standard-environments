"use client";

import { Button } from "@/components/ui/button";
import { nextOpenRange, openInRange, type CampaignRange } from "@/lib/campaign-range";

/** The "next N open" shortcuts, as sizes people pick most. */
const NEXT_OPEN = [10, 50, 100] as const;

/** A tile as the range fields read it. */
interface RangeTile {
  readonly ordinal: number;
  readonly state: string;
}

/** The number in *value*, held inside the benchmark. */
function clamped(value: string, taskTotal: number): number {
  const parsed = Math.trunc(Number(value));
  return Math.min(Math.max(Number.isFinite(parsed) ? parsed : 1, 1), taskTotal);
}

/** Picks a task range and says how much of it a launch would claim. */
export function CampaignRangeFields({
  range,
  taskTotal,
  tiles,
  onChange,
}: {
  range: CampaignRange;
  taskTotal: number;
  tiles: readonly RangeTile[];
  onChange: (range: CampaignRange) => void;
}) {
  const open = openInRange(tiles, range);
  const size = range.last - range.first + 1;
  return (
    <fieldset className="flex flex-wrap items-end gap-3">
      <legend className="section-label mb-2">Tasks</legend>
      <label className="grid gap-1 font-mono text-[10.5px] text-faint">
        From
        <input
          className="input w-24"
          type="number"
          min={1}
          max={taskTotal}
          value={range.first}
          onChange={(event) => {
            const first = clamped(event.target.value, taskTotal);
            onChange({ first, last: Math.max(first, range.last) });
          }}
        />
      </label>
      <label className="grid gap-1 font-mono text-[10.5px] text-faint">
        To
        <input
          className="input w-24"
          type="number"
          min={1}
          max={taskTotal}
          value={range.last}
          onChange={(event) => {
            const last = clamped(event.target.value, taskTotal);
            onChange({ first: Math.min(range.first, last), last });
          }}
        />
      </label>
      <p role="status" className="pb-1 font-mono text-[11px] text-muted">
        {open} of {size} open
      </p>
      {NEXT_OPEN.map((count) => {
        const next = nextOpenRange(tiles, taskTotal, count);
        return (
          <Button
            key={count}
            type="button"
            variant="ghost"
            size="sm"
            disabled={next === null}
            onClick={() => { if (next) onChange(next); }}
          >
            Next {count} open
          </Button>
        );
      })}
    </fieldset>
  );
}
