import { expect, it } from "vitest";
import { cacheableKey } from "./protocol";

it.each([
  ["custom-benchmarks", "owner", "list"],
  ["custom-benchmarks", "owner", "benchmark"],
  ["custom-benchmarks", "owner", "benchmark", "leaderboard", "groups-summary"],
  ["custom-benchmarks", "owner", "benchmark", "leaderboard", "group-id", "partition-id", 2, 0],
  ["datasets", "apex", "leaderboard", { section: "completed" }],
])("persists benchmark browsing read key %j", (...key) => {
  expect(cacheableKey(key)).toBe(true);
});

it.each([
  ["custom-benchmarks", "owner", "benchmark", "leaderboard", "model-groups", "custom"],
  ["custom-benchmarks", "owner", "benchmark", "leaderboard", "model-groups", "custom", "page"],
  ["dataset-groups", "owner", "dataset", "model-groups", "public", "page"],
  ["custom-benchmarks", "owner", "benchmark", "leaderboard", "groups"],
  ["custom-benchmarks", "owner", "benchmark", "leaderboard", "settings"],
  ["custom-benchmarks", "owner", "benchmark", "members"],
  ["custom-benchmarks", "owner", "benchmark", "rounds"],
  ["custom-benchmarks", "taxonomy"],
  ["task-drafts", "owner", "task"],
  ["credentials", "owner"],
  ["trajectories", "trial"],
])("excludes editor and unrelated query key %j", (...key) => {
  expect(cacheableKey(key)).toBe(false);
});
