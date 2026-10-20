import { partialMatchKey, QueryClient } from "@tanstack/react-query";
import { expect, it } from "vitest";
import { analyzeReportKey, leaderboardPageKey } from "./comparison-query-keys";

/** Partial object keys select only retained reports with the same evidence and authorization scope. */
it("matches Analyze reports by named trial, freshness, viewer, target, workspace and comparison fields", () => {
  const client = new QueryClient();
  const scope = { trialIds: "trial-a", freshAfter: 42, comparisonScope: "group-a" };
  const key = analyzeReportKey("alice", "row-a", "metrics", { picked: "older", ...scope, liveRevision: "1" });
  client.setQueryData(key, "retained");
  for (const changed of [{ trialIds: "trial-b" }, { freshAfter: 43 }, { comparisonScope: "group-b" }]) {
    client.setQueryData(analyzeReportKey("alice", "row-a", "metrics", { ...scope, ...changed }), "unrelated");
  }
  client.setQueryData(analyzeReportKey("bob", "row-a", "metrics", scope), "other viewer");
  client.setQueryData(analyzeReportKey("alice", "row-b", "metrics", scope), "other target");
  client.setQueryData(analyzeReportKey("alice", "row-a", "analysis", scope), "other workspace");
  expect(client.getQueriesData({ queryKey: analyzeReportKey("alice", "row-a", "metrics", scope) }).map(([, data]) => data)).toEqual(["retained"]);
  client.clear();
});

/** Page retention follows named comparison dimensions while allowing another offset or historical revision. */
it("retains leaderboard placeholders only in the same named group partition and authorization boundary", () => {
  const scope = { groupId: "group-a", partitionId: "partition-a", freshAfter: 42 };
  const oldPage = leaderboardPageKey("alice", "benchmark-a", { ...scope, revision: "older", offset: 50 });
  expect(partialMatchKey(oldPage, leaderboardPageKey("alice", "benchmark-a", scope))).toBe(true);
  for (const changed of [{ groupId: "group-b" }, { partitionId: "partition-b" }, { freshAfter: 43 }]) {
    expect(partialMatchKey(oldPage, leaderboardPageKey("alice", "benchmark-a", { ...scope, ...changed }))).toBe(false);
  }
  expect(partialMatchKey(oldPage, leaderboardPageKey("bob", "benchmark-a", scope))).toBe(false);
  expect(partialMatchKey(oldPage, leaderboardPageKey("alice", "benchmark-b", scope))).toBe(false);
});
