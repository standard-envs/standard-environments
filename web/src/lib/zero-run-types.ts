import type { queries } from "../../../services/zero/src/queries";

/** What `runs.list` takes: the query's own input, so the filters stay one fact. */
export type ZeroRunListArgs = Parameters<typeof queries.runs.list>[0];
/** What `runs.active` takes: the query's own input. */
export type ZeroRunActiveArgs = Parameters<typeof queries.runs.active>[0];
/** The row a page starts after: the last row of the page before, with the values the sort reads. */
export type ZeroRunCursor = NonNullable<ZeroRunListArgs["start"]>;
/** One stored run row: the public run json REST serves, and the columns the cursor and the sort read. */
export type ZeroRunRow = { jobId: string; row: unknown; submittedAt: number; statusRank: number; hasReward: boolean; bestReward: number | null; preferenceParts?: readonly { preference: unknown }[] };
