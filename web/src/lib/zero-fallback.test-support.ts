import type { FallbackReason } from "./page-reads";

/** The reasons only a stored leaderboard page can give; `zero-leaderboard-page.test.tsx` drives them and
 *  `zero-fallback.test.tsx` drives every other registry reason, so a new reason has to be in one of the two. */
export type LeaderboardReason = Extract<FallbackReason, "no-row" | "uncut">;

/** The reason the per-read deadline reports; `zero-reads-deadline.test.tsx` and `zero-leaderboard-page.test.tsx` drive it, so this file has no case. */
export type DeadlineReason = Extract<FallbackReason, "slow">;

/** The reason a board's later parts report when their digest never matches; `analyze-board-first-view.test.tsx` drives it. */
export type MismatchReason = Extract<FallbackReason, "mismatch">;
