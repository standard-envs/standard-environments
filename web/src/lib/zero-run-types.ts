import type { queries } from "../../../services/zero/src/queries";

/** What `runs.list` takes: the query's own input, so the filters stay one fact. */
export type ZeroRunListArgs = Parameters<typeof queries.runs.list>[0];
/** What `runs.active` takes: the query's own input. */
export type ZeroRunActiveArgs = Parameters<typeof queries.runs.active>[0];
/** The row a page starts after: the last row of the page before, with the values the sort reads. */
export type ZeroRunCursor = NonNullable<ZeroRunListArgs["start"]>;
/** One trial's stored outcome as `runs.byFamily` publishes it: the facts a family's totals fold. */
export type ZeroRunOutcome = { configuration?: unknown; eligible?: unknown; graded?: unknown; solved?: unknown; reward?: unknown; grades?: unknown };

/** One stored run row: the public run json REST serves, the columns the cursor, the sort and a family's totals read, and the parts this viewer's keys open. */
export type ZeroRunRow = { jobId: string; row: unknown; submittedAt: number; statusRank: number; hasReward: boolean; bestReward: number | null; graded: boolean; preferenceParts?: readonly { preference: unknown }[]; outcomeParts?: readonly { outcomes?: Readonly<Record<string, ZeroRunOutcome>> | null }[] };
