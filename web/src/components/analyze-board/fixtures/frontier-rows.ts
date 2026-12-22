import stored from "./stored-board.json";

type Row = (typeof stored.frontier)[number];
type Point = Partial<{ value: number; reward: number; ci_low: number | null; ci_high: number | null; tasks: number; shared: boolean }>;

/** Stored frontier row *r* with *to*'s fields, and both cards' points moved to its cost and time, with *at*'s fields on each. */
export const moved = (r: Row, to: Partial<Omit<Row, "points">>, at: Point = {}) => {
  const row = { ...r, ...to };
  return { ...row, points: { cost: { ...r.points.cost, value: row.cost, ...at }, wall: { ...r.points.wall, value: row.wall, ...at } } };
};
