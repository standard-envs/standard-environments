/** A contributor's range of benchmark tasks, numbered from 1 as the page shows them. */
export interface CampaignRange {
  readonly first: number;
  readonly last: number;
}

/** A tile as a range reads it. */
interface RangeTile {
  readonly ordinal: number;
  readonly state: string;
}

/** The zero-based ordinals someone holds; a task with no row or an `open` row is free. */
function heldOrdinals(tiles: readonly RangeTile[]): Set<number> {
  return new Set(tiles.filter((tile) => tile.state !== "open").map((tile) => tile.ordinal));
}

/** How many tasks of *range* a join would claim. */
export function openInRange(tiles: readonly RangeTile[], range: CampaignRange): number {
  const held = heldOrdinals(tiles);
  let open = 0;
  for (let ordinal = range.first - 1; ordinal < range.last; ordinal += 1) {
    if (!held.has(ordinal)) open += 1;
  }
  return open;
}

/** How many tasks a start or a join offers before the person picks a range. */
export const FIRST_RANGE = 10;

/** The shortest range holding the next *count* open tasks, or null with none left. */
export function nextOpenRange(tiles: readonly RangeTile[], taskTotal: number, count: number): CampaignRange | null {
  const held = heldOrdinals(tiles);
  let first: number | null = null;
  let last: number | null = null;
  let found = 0;
  for (let ordinal = 0; ordinal < taskTotal && found < count; ordinal += 1) {
    if (held.has(ordinal)) continue;
    first ??= ordinal + 1;
    last = ordinal + 1;
    found += 1;
  }
  return first === null || last === null ? null : { first, last };
}
