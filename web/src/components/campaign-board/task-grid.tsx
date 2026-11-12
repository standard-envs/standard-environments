"use client";

import { useRouter } from "next/navigation";
import { memo, useMemo, useRef, type CSSProperties, type KeyboardEvent, type MouseEvent, type PointerEvent } from "react";

import type { CampaignTask } from "@/data/campaigns-client";
import { contributorColor, contributorInitials } from "@/lib/campaign-contributor";
import type { CampaignRange } from "@/lib/campaign-range";
import { cn } from "@/lib/utils";

/** The page a tile opens: the score once finished, the live run while it runs. */
export function tileHref(tile: CampaignTask): string | null {
  if (tile.trialId) return `/trials/${tile.trialId}`;
  return tile.jobId ? `/tasks/${tile.taskId}?job=${encodeURIComponent(tile.jobId)}` : null;
}

/** The tile's size for a benchmark, in pixels, so a short one reads and a long one fits. */
function tileSize(taskTotal: number): number {
  if (taskTotal <= 120) return 36;
  return taskTotal <= 1200 ? 20 : 12;
}

/** Whether a finished task's score is one the leaderboard cannot count yet. */
export function notOnLeaderboard(tile: CampaignTask): boolean {
  return tile.state === "finished" && tile.lastFailure === "not_comparable";
}

/** What a tile says on hover and to a screen reader. */
function tileLabel(ordinal: number, tile: CampaignTask | undefined): string {
  if (!tile) return `Task ${ordinal + 1}: open`;
  const waiting = notOnLeaderboard(tile);
  return [
    `Task ${ordinal + 1}: ${tile.taskName}`,
    tile.state,
    ...(tile.contributorLabel ? [tile.contributorLabel] : []),
    ...(tile.reward !== null ? [tile.reward.toFixed(2)] : []),
    ...(waiting ? ["not on the leaderboard yet"] : []),
    ...(tile.returnCount > 0
      ? [`returned ${tile.returnCount}x${tile.lastFailure && !waiting ? ` (${tile.lastFailure})` : ""}`]
      : []),
  ].join(" · ");
}

/** The state classes of a tile; a finished one takes its colour from its reward. */
function tileClass(tile: CampaignTask | undefined): string {
  switch (tile?.state) {
    case "claimed":
      return "border-2 text-muted";
    case "running":
      return "text-black/80 motion-safe:animate-[pulse_1.6s_ease-in-out_infinite]";
    case "finished":
      return "text-accent-fg";
    default:
      return "bg-elev text-faint hover:bg-border-soft";
  }
}

/** A tile's colours: its holder's outline while pledged, their fill while running, its score once finished. */
function tileStyle(tile: CampaignTask | undefined): CSSProperties | undefined {
  if (tile?.state === "finished" && tile.reward !== null) {
    return { backgroundColor: `color-mix(in oklab, var(--ok) ${Math.round(tile.reward * 100)}%, var(--err))` };
  }
  if (!tile?.contributorRef) return undefined;
  const color = contributorColor(tile.contributorRef);
  if (tile.state === "running") return { backgroundColor: color };
  return tile.state === "claimed" ? { borderColor: color } : undefined;
}

/** Whether a tile would draw the same, so one row's update repaints one tile. */
export function sameTile(a: TileProps, b: TileProps): boolean {
  return (
    a.selected === b.selected &&
    a.numbered === b.numbered &&
    a.tile?.updatedAt === b.tile?.updatedAt &&
    a.tile?.state === b.tile?.state
  );
}

interface TileProps {
  readonly ordinal: number;
  readonly tile: CampaignTask | undefined;
  readonly selected: boolean;
  readonly numbered: boolean;
}

/** One task; the grid owns every event, so a tile holds no handler. */
const Tile = memo(function Tile({ ordinal, tile, selected, numbered }: TileProps) {
  const href = tile ? tileHref(tile) : null;
  const label = tileLabel(ordinal, tile);
  const shared = {
    "data-ordinal": ordinal,
    title: label,
    "aria-label": label,
    tabIndex: ordinal === 0 ? 0 : -1,
    style: tileStyle(tile),
    className: cn(
      "relative grid aspect-square place-items-center rounded-[3px] font-mono text-[10px] leading-none",
      tileClass(tile),
      selected && "ring-2 ring-accent",
    ),
  };
  const held = tile?.contributorRef ? tile : undefined;
  const body = (
    <>
      {numbered ? (held && held.state !== "finished" ? contributorInitials(held.contributorLabel) : ordinal + 1) : null}
      {held?.state === "finished" && held.contributorRef ? (
        <span
          aria-hidden
          className="absolute bottom-0 left-0 size-1.5 rounded-full ring-1 ring-black/30"
          style={{ backgroundColor: contributorColor(held.contributorRef) }}
        />
      ) : null}
      {tile && tile.returnCount > 0 ? (
        <span aria-hidden className="absolute right-0 top-0 size-1.5 rounded-full bg-warn" />
      ) : null}
      {tile && notOnLeaderboard(tile) ? (
        <span aria-hidden data-mark="not-on-leaderboard" className="absolute left-0 top-0 size-1.5 rounded-full bg-model ring-1 ring-black/30" />
      ) : null}
    </>
  );
  return href ? (
    <a href={href} draggable={false} {...shared}>{body}</a>
  ) : (
    <button type="button" {...shared}>{body}</button>
  );
}, sameTile);

/** The tile under an event, with its ordinal. */
function tileAt(target: EventTarget): { element: HTMLElement; ordinal: number } | null {
  const element = target instanceof Element ? target.closest<HTMLElement>("[data-ordinal]") : null;
  return element ? { element, ordinal: Number(element.dataset.ordinal) } : null;
}

/** One entry of the legend: a swatch drawn the way the grid draws that state. */
function LegendEntry({ className, style, children }: { className: string; style?: CSSProperties; children: string }) {
  return (
    <li className="flex items-center gap-1.5">
      <span aria-hidden className={cn("size-2.5 rounded-[2px]", className)} style={style} />
      {children}
    </li>
  );
}

/** What each tile state means, and how a viewer picks a range when they can. */
function TileLegend({ selectable, filling }: { selectable: boolean; filling: boolean }) {
  return (
    <div className="mt-3 flex flex-wrap items-center justify-between gap-x-6 gap-y-1 font-mono text-[10.5px] text-faint">
      <ul aria-label="Tile states" className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <LegendEntry className="w-6" style={{ background: "linear-gradient(in oklab to right, var(--err), var(--ok))" }}>
          Finished, low to high score
        </LegendEntry>
        <LegendEntry className="bg-accent/70">Running, in its holder&apos;s colour</LegendEntry>
        <LegendEntry className="border-2 border-border">{filling ? "Pledged" : "Waiting to run"}</LegendEntry>
        <LegendEntry className="bg-elev">Open</LegendEntry>
        <LegendEntry className="size-1.5 rounded-full bg-warn">Returned</LegendEntry>
        <LegendEntry className="size-1.5 rounded-full bg-model">Scored, not on the leaderboard yet</LegendEntry>
      </ul>
      {selectable ? <p>Drag across open tasks to pick a range.</p> : null}
    </div>
  );
}

/** Every task of a benchmark. Dragging fills *onRange*, and a taken tile opens its run. */
export function CampaignTaskGrid({
  taskTotal,
  tiles,
  range,
  onRange,
  filling = false,
}: {
  taskTotal: number;
  tiles: readonly CampaignTask[];
  range: CampaignRange | null;
  onRange?: (range: CampaignRange) => void;
  /** Held tiles are pledges, which run nothing until the campaign fills. */
  filling?: boolean;
}) {
  const router = useRouter();
  const drag = useRef<{ anchor: number; moved: boolean } | null>(null);
  const byOrdinal = useMemo(() => new Map(tiles.map((tile) => [tile.ordinal, tile])), [tiles]);
  const size = tileSize(taskTotal);

  /** Remember where a drag began; the first tile it reaches makes it a drag. */
  function onPointerDown(event: PointerEvent<HTMLDivElement>) {
    const under = tileAt(event.target);
    drag.current = onRange && event.button === 0 && under ? { anchor: under.ordinal, moved: false } : null;
  }

  /** Stretch the range to the tile under the pointer. */
  function onPointerOver(event: PointerEvent<HTMLDivElement>) {
    const under = tileAt(event.target);
    if (!drag.current || !under) return;
    if (event.buttons !== 1) {
      drag.current = null;
      return;
    }
    if (under.ordinal === drag.current.anchor && !drag.current.moved) return;
    drag.current.moved = true;
    const { anchor } = drag.current;
    onRange?.({ first: Math.min(anchor, under.ordinal) + 1, last: Math.max(anchor, under.ordinal) + 1 });
  }

  /** A click on a taken tile opens its run, and on an open one picks that task. */
  function onClick(event: MouseEvent<HTMLDivElement>) {
    // A keyboard click has detail 0, so a drag let go outside the grid does not swallow it.
    const dragged = event.detail > 0 && drag.current?.moved;
    drag.current = null;
    const under = tileAt(event.target);
    if (dragged) {
      event.preventDefault();
    } else if (under?.element instanceof HTMLAnchorElement) {
      if (event.metaKey || event.ctrlKey || event.shiftKey) return;
      event.preventDefault();
      router.push(under.element.getAttribute("href") ?? "");
    } else if (under) {
      onRange?.({ first: under.ordinal + 1, last: under.ordinal + 1 });
    }
  }

  /** Arrow keys walk the tiles, which share one tab stop. */
  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
    const element = tileAt(event.target)?.element;
    const next = event.key === "ArrowRight" ? element?.nextElementSibling : element?.previousElementSibling;
    if (next instanceof HTMLElement) {
      event.preventDefault();
      next.focus();
    }
  }

  // Review finding shown invalid: one drag step on 7,280 tiles, the largest benchmark, took a
  // median 13 ms in jsdom (Oct 31), because `sameTile` skips every tile that did not change.
  return (
    <>
      <div
        role="group"
        aria-label="Benchmark tasks"
        className="grid max-h-[28rem] select-none gap-0.5 overflow-y-auto p-0.5"
        style={{ gridTemplateColumns: `repeat(auto-fill, minmax(${size}px, 1fr))` }}
        onPointerDown={onPointerDown}
        onPointerOver={onPointerOver}
        onClick={onClick}
        onKeyDown={onKeyDown}
        onDragStart={(event) => event.preventDefault()}
      >
        {Array.from({ length: taskTotal }, (_unused, ordinal) => {
          const tile = byOrdinal.get(ordinal);
          const inRange = range !== null && ordinal >= range.first - 1 && ordinal <= range.last - 1;
          return (
            <Tile
              key={ordinal}
              ordinal={ordinal}
              tile={tile}
              selected={inRange && (!tile || tile.state === "open")}
              numbered={size > 20}
            />
          );
        })}
      </div>
      <TileLegend selectable={Boolean(onRange)} filling={filling} />
    </>
  );
}
