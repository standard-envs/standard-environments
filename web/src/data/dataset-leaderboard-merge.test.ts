import { expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { ScoresStatus } from "@/components/scores-status";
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

it("keeps score flags from a usable progress section", /** Progress-only score state reaches the combined leaderboard. */ () => {
  const section = progress(false, 200);
  section.data = { ...section.data, scoresStale: true, scoresUpdating: true };
  const merged = mergeLeaderboardSections(completed(false), section, true, 100, { completed: 4, progress: 5 });
  expect(merged).toMatchObject({ scoresStale: true, scoresUpdating: true });
});

it("combines each score flag independently and clears them when both sections settle", /** Either section can report each score state. */ () => {
  const snapshot = { ...completed(false), scoresStale: true, scoresUpdating: false };
  const section = progress(false, 200);
  section.data = { ...section.data, scoresStale: false, scoresUpdating: true };
  const merged = mergeLeaderboardSections(snapshot, section, true, 100, { completed: 4, progress: 5 });
  expect(merged).toMatchObject({ scoresStale: true, scoresUpdating: true });
  expect(renderToStaticMarkup(createElement(ScoresStatus, { stale: merged!.scoresStale!, updating: merged!.scoresUpdating! })))
    .toContain("Scores may be stale");

  section.data = completed(false);
  expect(mergeLeaderboardSections(completed(false), section, true, 100, { completed: 4, progress: 5 }))
    .toMatchObject({ scoresStale: false, scoresUpdating: false });
});

it("preserves snapshot score flags when progress flags are clear or absent", /** A progress answer cannot clear snapshot state. */ () => {
  const snapshot = { ...completed(false), scoresStale: true, scoresUpdating: true };
  const section = progress(false, 200);
  section.data = { ...section.data, scoresStale: undefined, scoresUpdating: false };
  expect(mergeLeaderboardSections(snapshot, section, true, 100, { completed: 4, progress: 5 }))
    .toMatchObject({ scoresStale: true, scoresUpdating: true });
});

it.each([{ isError: true }, { isPlaceholderData: true }])("ignores unusable non-Building progress score flags: %o", /** Held or failed progress must not supply status. */ (extra) => {
  const section = progress(false, 200, extra);
  section.data = { ...section.data, scoresStale: true, scoresUpdating: true };
  expect(mergeLeaderboardSections(completed(false), section, true, 100, { completed: 4, progress: 5 }))
    .toMatchObject({ scoresStale: false, scoresUpdating: false });
});

it("does not let an older Building answer override snapshot flags", /** Older Building responses cannot erase score state. */ () => {
  const snapshot = { ...completed(false), scoresStale: true, scoresUpdating: true };
  expect(mergeLeaderboardSections(snapshot, progress(true, 200), true, 100, { completed: 5, progress: 4 })).toBe(snapshot);
});

it("accepts a Building answer with equal start order only when received later", /** Completion time breaks equal start orders. */ () => {
  const merged = mergeLeaderboardSections(completed(false), progress(true, 101), true, 100, { completed: 5, progress: 5 });
  expect(merged).toMatchObject({ building: true, scoresStale: false, scoresUpdating: false });
});
