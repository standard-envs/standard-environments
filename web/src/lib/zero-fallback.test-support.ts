import type { FallbackReason } from "./page-reads";

/** The reasons only a stored leaderboard page can give; `zero-leaderboard-page.test.tsx` drives them and
 *  `zero-fallback.test.tsx` drives every other registry reason, so a new reason has to be in one of the two. */
export type LeaderboardReason = Extract<FallbackReason, "no-row" | "uncut">;

/** The reason the per-read deadline (lane 09a) reports; this lane only registers it, so no provider case drives it here. */
export type DeadlineReason = Extract<FallbackReason, "slow">;
