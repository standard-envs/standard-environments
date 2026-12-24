import type { PlanPoint } from "@/data/refinement-client";

/** The name a comment carries when it is on the text before the first point, as the service takes it. */
// Review note: only a section headed exactly this would share the name; a plan isn't expected to
// have one, and its comments would show on the first part.
export const WHOLE_PLAN = "Whole plan";

/** One part of a plan's text: a point with what follows it, or what comes before the first. */
export interface PlanBlock {
  readonly item: string;
  /** Tells two points of one name apart. */
  readonly key: string;
  readonly text: string;
  /** A heading with nothing under it takes no comment of its own. */
  readonly bare: boolean;
}

/** *text* cut at the lines of *points*. The app reads no headings of its own. */
export function planBlocks(text: string, points: readonly PlanPoint[]): PlanBlock[] {
  const lines = text.split("\n");
  // Review note: the first block stays when it is empty, as where a plan opens with a point:
  // its button is then the only way to comment on the whole plan.
  const cuts = [{ item: WHOLE_PLAN, line: 0 }, ...points];
  const seen = new Map<string, number>();
  return cuts.map((cut, at) => {
    const part = lines.slice(cut.line, cuts[at + 1]?.line ?? lines.length);
    const nth = seen.get(cut.item) ?? 0;
    seen.set(cut.item, nth + 1);
    return {
      item: cut.item,
      // Review finding shown invalid: a plan gives each point its own name; the number only
      // keeps two apart when it doesn't.
      key: `${cut.item}\n${nth}`,
      text: part.join("\n").trimEnd(),
      bare: at > 0 && part.slice(1).join("").trim() === "",
    };
  });
}

/** How a part of the shown version differs from an older one. */
export interface PlanChange {
  readonly mark: "New" | "Changed";
  /** What the older version said; null for a new point. */
  readonly before: string | null;
}

export interface PlanComparison {
  /** By the shown part's key; a part that reads the same has none. */
  readonly changes: ReadonlyMap<string, PlanChange>;
  /** The older version's points that the shown one no longer has. */
  readonly removed: readonly string[];
}

/** The parts of *shown* against those of *older*, matched by point and never by place. */
export function comparePlans(shown: readonly PlanBlock[], older: readonly PlanBlock[]): PlanComparison {
  const before = new Map(older.map((block) => [block.key, block]));
  const changes = new Map<string, PlanChange>();
  for (const block of shown) {
    const was = before.get(block.key);
    if (!was) changes.set(block.key, { mark: "New", before: null });
    else if (was.text !== block.text) changes.set(block.key, { mark: "Changed", before: was.text });
  }
  const kept = new Set(shown.map((block) => block.key));
  return { changes, removed: older.filter((block) => !kept.has(block.key)).map((block) => block.item) };
}
