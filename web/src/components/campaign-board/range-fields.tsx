"use client";

import { useState } from "react";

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

/** One end of the range: typing stays a draft until it makes a valid range, so a half-typed
 * number never moves the other end, and leaving the field settles whatever is left. */
function RangeBound({
  label,
  value,
  taskTotal,
  fits,
  onBound,
}: {
  label: string;
  value: number;
  taskTotal: number;
  /** Whether this number keeps the range in order. */
  fits: (bound: number) => boolean;
  onBound: (bound: number) => void;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  return (
    <label className="grid gap-1 font-mono text-[10.5px] text-faint">
      {label}
      <input
        className="input w-24"
        type="number"
        min={1}
        max={taskTotal}
        value={draft ?? value}
        onChange={(event) => {
          setDraft(event.target.value);
          const bound = Number(event.target.value);
          if (Number.isInteger(bound) && bound >= 1 && bound <= taskTotal && fits(bound)) onBound(bound);
        }}
        onBlur={() => {
          if (draft) onBound(clamped(draft, taskTotal));
          setDraft(null);
        }}
      />
    </label>
  );
}

/** Picks a task range and says how many tasks a launch would claim of all those still open. */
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
  // Review findings shown invalid: the total reads the same tiles as the range count and the grid,
  // so a score adopted at claim time is unknown to all three alike; and the held set rebuilt per
  // render is five linear passes over the tiles, with no measured delay behind a memo.
  const openTotal = openInRange(tiles, { first: 1, last: taskTotal });
  return (
    <fieldset className="flex flex-wrap items-end gap-3">
      <legend className="section-label mb-2">Tasks</legend>
      <RangeBound
        label="From"
        value={range.first}
        taskTotal={taskTotal}
        fits={(first) => first <= range.last}
        onBound={(first) => onChange({ first, last: Math.max(first, range.last) })}
      />
      <RangeBound
        label="To"
        value={range.last}
        taskTotal={taskTotal}
        fits={(last) => last >= range.first}
        onBound={(last) => onChange({ first: Math.min(range.first, last), last })}
      />
      <p role="status" className="pb-1 font-mono text-[11px] text-muted">
        {open} of {openTotal} open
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
