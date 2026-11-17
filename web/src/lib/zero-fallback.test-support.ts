import type { FallbackReason } from "./page-reads";

/** The reasons only a stored leaderboard page can give; `zero-leaderboard-page.test.tsx` drives them and
 *  `zero-fallback.test.tsx` drives every other registry reason, so a new reason has to be in one of the two. */
export type LeaderboardReason = Extract<FallbackReason, "no-row" | "uncut">;

/** The reason lane 09a's per-read deadline reports; registered here so both PRs share one name, so no case drives it (review finding shown invalid). */
export type DeadlineReason = Extract<FallbackReason, "slow">;
