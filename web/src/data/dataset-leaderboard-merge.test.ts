import { expect, it } from "vitest";

import type { DatasetLeaderboardPage } from "./dataset-client";
import { mergeLeaderboardSections } from "./hooks";

/** A complete leaderboard page, with only `building` varying. */
function completed(building: boolean): DatasetLeaderboardPage {
  return {
    items: [], total: 0, limit: 50, offset: 0, taskCount: 0, nearestIncompleteRound: null,
    incompleteRoundTotal: 0, incompleteRoundOffset: 0, scoresUpdating: false, scoresStale: false, building,
  };
}

/** The progress section as the merge sees it. */
function progress(building: boolean, dataUpdatedAt: number, extra: { isError?: boolean; isPlaceholderData?: boolean } = {}) {
  return { data: completed(building), isError: false, isPlaceholderData: false, dataUpdatedAt, ...extra };
}

it("ignores a building progress read that started before the completed read", /** A reversed response cannot win over the newer read. */ () => {
  const page = completed(false);
  expect(mergeLeaderboardSections(page, progress(true, 10), true, 100, { completed: 5, progress: 4 })).toBe(page);
});

it("keeps a building progress read that started after the completed read", /** The newer read still tells the page it is building. */ () => {
  const merged = mergeLeaderboardSections(completed(false), progress(true, 10), true, 100, { completed: 4, progress: 5 });
  expect(merged).toMatchObject({ building: true, items: [], total: 0 });
});

it("gives an equal start and timestamp to completed", /** Equal evidence never lets stale Building state win. */ () => {
  const page = completed(false);
  expect(mergeLeaderboardSections(page, progress(true, 100), true, 100, { completed: 5, progress: 5 })).toBe(page);
});

it("keeps a completed Building page whatever progress says", /** The completed section is the authority while it is building. */ () => {
  const page = completed(true);
  expect(mergeLeaderboardSections(page, progress(false, 200), true, 100, { completed: 4, progress: 5 })).toBe(page);
});

it("ignores error and placeholder progress answers", /** A failed or held progress read cannot blank a ready page. */ () => {
  const page = completed(false);
  expect(mergeLeaderboardSections(page, progress(true, 200, { isError: true }), true, 100, { completed: 4, progress: 5 })).toBe(page);
  expect(mergeLeaderboardSections(page, progress(true, 200, { isPlaceholderData: true }), true, 100, { completed: 4, progress: 5 })).toBe(page);
});
