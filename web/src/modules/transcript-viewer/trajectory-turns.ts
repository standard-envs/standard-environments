/**
 * Turn grouping for a trial timeline (ticket 140.B, reshaped in 414).
 *
 * ATIF carries no turn markers, so a turn is derived: the span from one
 * non-agent step (`system`/`user`, projected as `setup`) to the next. Inside a
 * turn every row stands on its own line: a tool call, a thought, a paragraph
 * of narration, a chunk of raw output. Nothing collapses behind a count
 * (principal, 2026-09-16: "each tool call should be its own line").
 *
 * Pure and dependency-free on purpose: this is the thing both the recorded and
 * the live path can share, and a function that takes steps and returns a plan
 * is a function a unit test can pin without rendering anything.
 */

import type { TranscriptStep } from "@/contracts";

export interface TranscriptTurn {
  readonly id: string;
  /** 1-based, for the turn strip. */
  readonly index: number;
  /** The `setup` steps that opened this turn. Empty for an implicit first. */
  readonly prelude: readonly TranscriptStep[];
  /** Every other row of the turn, in timeline order. */
  readonly rows: readonly TranscriptStep[];
  /** How many of the rows are tool calls. */
  readonly toolCalls: number;
}

export interface TrajectoryOutline {
  readonly turns: readonly TranscriptTurn[];
  /** False for a single-turn trajectory, which renders with no turn chrome. */
  readonly multiTurn: boolean;
}

/** A run of raw output rows renders as one continuous text; every other row alone. */
export type RowGroup =
  | { readonly kind: "row"; readonly step: TranscriptStep }
  | {
      readonly kind: "output";
      readonly steps: readonly TranscriptStep[];
      /** A slice of a longer run: it continues the slice before or after it. */
      readonly joinedBefore?: boolean;
      readonly joinedAfter?: boolean;
      /** The whole run's duration, which its last slice shows. */
      readonly runDurationMs?: number;
    };

/** Adjacent raw chunks belong together: a poll boundary is not a line break.
 * One group grows in place, so a long run costs its length, not its square. */
export function groupRows(rows: readonly TranscriptStep[]): RowGroup[] {
  const groups: RowGroup[] = [];
  let run: TranscriptStep[] | null = null;
  for (const step of rows) {
    if (step.kind === "output") {
      if (run === null) {
        run = [step];
        groups.push({ kind: "output", steps: run });
      } else {
        run.push(step);
      }
    } else {
      run = null;
      groups.push({ kind: "row", step });
    }
  }
  return groups;
}

/** One turn's share of a segment: its prelude only in the turn's first part. */
export interface SegmentPart {
  readonly turn: TranscriptTurn;
  readonly prelude: readonly TranscriptStep[];
  readonly groups: readonly RowGroup[];
  /** Not the turn's first part: its header says so. */
  readonly continued: boolean;
}

/** Rows that mount together: whole small turns, or a slice of a long one. */
export interface TimelineSegment {
  readonly id: string;
  readonly parts: readonly SegmentPart[];
  /** Preludes plus row groups and output chunks: the budget a segment fills. */
  readonly rowCount: number;
  /** Lines the segment shows (an output slice counts its line ends), for its placeholder. */
  readonly lineCount: number;
}

/** Rows per segment: 50,000 steps mounted at once froze Chrome for 25.8 s. */
export const SEGMENT_ROWS = 200;

/** Split turns into segments of about *size* rows, keeping every row in order. */
export function segmentTimeline(
  turns: readonly TranscriptTurn[],
  size: number = SEGMENT_ROWS,
  expanded = false,
): TimelineSegment[] {
  const segments: TimelineSegment[] = [];
  let parts: SegmentPart[] = [];
  let count = 0;
  let lines = 0;
  /** Close the open segment, if it holds any part, and start an empty one. */
  const closeSegment = () => {
    if (parts.length === 0) return;
    const first = parts[0]!;
    const firstRow = first.prelude[0]?.id ?? (first.groups[0] ? groupId(first.groups[0]) : first.turn.id);
    segments.push({ id: `segment:${firstRow}`, parts, rowCount: count, lineCount: lines });
    parts = [];
    count = 0;
    lines = 0;
  };
  for (const turn of turns) {
    let prelude: TranscriptStep[] = [];
    let groups: RowGroup[] = [];
    let continued = false;
    /** Add this turn's rows so far as a part; later rows start a continued part. */
    const closePart = () => {
      parts.push({ turn, prelude, groups, continued });
      prelude = [];
      groups = [];
      continued = true;
    };
    for (const setup of turn.prelude) {
      prelude.push(setup);
      count += 1;
      lines += rowLines(setup, expanded);
      if (count >= size) {
        closePart();
        closeSegment();
      }
    }
    for (const group of groupRows(turn.rows)) {
      if (group.kind === "row") {
        groups.push(group);
        count += 1;
        lines += rowLines(group.step, expanded);
      } else {
        // A raw-output run counts by its steps, so a long one spans segments too; it
        // splits only after a chunk that ends a line, so no word breaks across slices.
        const runDurationMs = group.steps.reduce((sum, step) => sum + step.durationMs, 0);
        for (let start = 0; start < group.steps.length; ) {
          let end = Math.min(start + Math.max(size - count, 1), group.steps.length);
          // A line end within one more budget, else the last one before the budget; a
          // run that never ends a line splits anyway.
          const furthest = Math.min(end + size, group.steps.length);
          let lineEnd = end;
          while (lineEnd < furthest && !endsLine(group.steps[lineEnd - 1]!)) lineEnd += 1;
          if (endsLine(group.steps[lineEnd - 1]!) || lineEnd === group.steps.length) {
            end = lineEnd;
          } else {
            let earlier = end - 1;
            while (earlier > start && !endsLine(group.steps[earlier - 1]!)) earlier -= 1;
            if (earlier > start) end = earlier;
          }
          const steps = group.steps.slice(start, end);
          groups.push({
            kind: "output",
            steps,
            joinedBefore: start > 0,
            joinedAfter: end < group.steps.length,
            runDurationMs,
          });
          count += steps.length;
          lines += shownLines(steps);
          start = end;
          if (count >= size && start < group.steps.length) {
            closePart();
            closeSegment();
          }
        }
      }
      if (count >= size) {
        closePart();
        closeSegment();
      }
    }
    if (prelude.length > 0 || groups.length > 0) closePart();
  }
  closeSegment();
  return segments;
}

/** Rows that stay one line until opened; every other row shows its prose in full. */
const ONE_LINE_KINDS: ReadonlySet<TranscriptStep["kind"]> = new Set([
  "setup",
  "tool",
  "reasoning",
  "output",
]);
// Markdown mounts in 22 s at 500 KB vs 0.4 s at 5 MB as plain text (Chrome, dev
// build); longer prose is shown whole as plain text.
export const PROSE_MARKDOWN_MAX_CHARS = 64 * 1024;
/** Placeholder lines for that plain-text box (`max-h-[40em]` at 12px, in 32 px rows). */
const LONG_PROSE_BOX_LINES = 15;
/** The prose column's width in characters (`max-w-[74ch]`), for wrapped lines; raw
 *  output runs wider, so wrapping it here over-reserves rather than collapsing. */
const PROSE_COLUMN = 74;

/** Placeholder lines for a tool's input box (`max-h-[12.5em]` at 11.5px, in 32 px rows). */
const INPUT_BOX_LINES = 5;

/** Lines a row shows before it mounts; *expanded* opens it as `expandPayloads` does. */
function rowLines(step: TranscriptStep, expanded: boolean): number {
  if (step.kind === "setup") {
    const detail = step.detail ? Math.ceil(step.detail.length / PROSE_COLUMN) : 0;
    return 1 + detail + payloadLines(step, expanded);
  }
  if (step.kind === "tool") {
    if (!expanded || !(step.input || step.result !== undefined || step.payload)) return 1;
    const result = step.result !== undefined ? 1 + boxLines(step.result) : 0;
    const legacy = !step.input && step.result === undefined ? boxLines(step.payload) : 0;
    return 1 + boxLines(step.input, INPUT_BOX_LINES) + result + legacy;
  }
  if (step.kind === "reasoning") return 1 + (expanded && step.detail ? proseLines(step.detail) : 0);
  if (ONE_LINE_KINDS.has(step.kind)) return 1;
  return 1 + (step.detail ? proseLines(step.detail) : 0) + payloadLines(step, expanded);
}

/** A row's context toggle, plus its payload box when opened. */
function payloadLines(step: TranscriptStep, expanded: boolean): number {
  return step.payload ? 1 + (expanded ? boxLines(step.payload) : 0) : 0;
}

/** Lines prose shows: its breaks and wraps as markdown, or the long-prose box. */
function proseLines(text: string): number {
  if (text.length > PROSE_MARKDOWN_MAX_CHARS) return LONG_PROSE_BOX_LINES;
  let breaks = 0;
  for (let at = text.indexOf("\n"); at >= 0; at = text.indexOf("\n", at + 1)) breaks += 1;
  return breaks + Math.ceil(text.length / PROSE_COLUMN);
}

/** Lines a scrolling box shows for *text*: its wrapped lines, up to *max*. */
function boxLines(text: string | undefined, max = LONG_PROSE_BOX_LINES): number {
  if (!text) return 0;
  let lines = 0;
  let start = 0;
  while (lines < max) {
    const at = text.indexOf("\n", start);
    const end = at < 0 ? text.length : at;
    lines += Math.max(1, Math.ceil((end - start) / PROSE_COLUMN));
    if (at < 0 || at === text.length - 1) break;
    start = at + 1;
  }
  return Math.min(max, lines);
}

/** Lines an inline output slice shows: each line across its chunks, wrapped, plus an open last line. */
function shownLines(steps: readonly TranscriptStep[]): number {
  let lines = 0;
  let column = 0;
  for (const step of steps) {
    const text = step.payload ?? step.detail;
    let start = 0;
    for (let at = text.indexOf("\n"); at >= 0; at = text.indexOf("\n", start)) {
      lines += Math.max(1, Math.ceil((column + at - start) / PROSE_COLUMN));
      column = 0;
      start = at + 1;
    }
    column += text.length - start;
  }
  const open = endsLine(steps[steps.length - 1]!) ? 0 : Math.max(1, Math.ceil(column / PROSE_COLUMN));
  return Math.max(1, lines + open);
}

/** Whether a raw chunk's shown text ends its line. */
function endsLine(step: TranscriptStep): boolean {
  return (step.payload ?? step.detail).endsWith("\n");
}

/** The id of a group's first step. */
function groupId(group: RowGroup): string {
  return group.kind === "output" ? group.steps[0]!.id : group.step.id;
}

/** Group a projected timeline into turns; rows keep their order inside each. */
export function outlineTrajectory(
  steps: readonly TranscriptStep[],
): TrajectoryOutline {
  const turns: TranscriptTurn[] = [];
  let prelude: TranscriptStep[] = [];
  let rows: TranscriptStep[] = [];
  let open = false;

  const close = () => {
    if (!open) return;
    const first = prelude[0] ?? rows[0];
    turns.push({
      id: `turn:${first?.id ?? turns.length}`,
      index: turns.length + 1,
      prelude,
      rows,
      toolCalls: rows.filter((row) => row.kind === "tool").length,
    });
    prelude = [];
    rows = [];
    open = false;
  };

  for (const step of steps) {
    if (step.kind === "setup") {
      // A second setup step in a row belongs to the same prelude; one that
      // follows agent work opens the next turn.
      if (rows.length > 0) close();
      prelude.push(step);
      open = true;
      continue;
    }
    open = true;
    rows.push(step);
  }
  close();

  return { turns, multiTurn: turns.length > 1 };
}
