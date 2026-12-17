import { expect, it } from "vitest";

import type { ZeroCampaignListRow } from "@/lib/zero-reads";

import type { Campaign } from "./campaigns-client";
import type { Identity } from "@/contracts";

import { campaignFromZero, campaignFromZeroDetail, orderCampaigns } from "./campaigns-hooks";

/** One replica campaign row with the fields the list uses. */
function zeroRow(overrides: Partial<ZeroCampaignListRow> = {}): ZeroCampaignListRow {
  return {
    campaignId: "11111111-1111-4111-8111-111111111111", datasetId: null, customBenchmarkId: null,
    status: "open", harness: "codex", harnessVersion: "1", provider: "openai", model: "m",
    reasoningEffort: null, taskTotal: 10, finishedCount: 1, runningCount: 0, claimedCount: 0,
    contributorCount: 1, scoreSoFar: null, publishError: null, createdAt: 1, firedAt: null,
    completedAt: null, endedAt: null, publishedAt: null, updatedAt: 1,
    dataset: null, benchmark: null, ...overrides,
  };
}

it("maps a replica row to the list's Campaign, naming the dataset or custom benchmark", /** The card fields REST joins. */ () => {
  const fromDataset = campaignFromZero(zeroRow({ dataset: { datasetId: "d1", name: "org/one", org: "org" } }));
  expect(fromDataset).toMatchObject({ benchmark: "org/one", benchmarkOrg: "org", setup: null, viewerCanEnd: false });
  const fromCustom = campaignFromZero(zeroRow({ benchmark: { benchmarkId: "b1", name: "custom/one" } }));
  expect(fromCustom).toMatchObject({ benchmark: "custom/one", benchmarkOrg: null });
});

it("orders like REST: filling, running, history, newest first, then id", /** Section rank, createdAt desc and the id tie-break. */ () => {
  const row = /** One ordered campaign row. */ (id: string, status: string, createdAt: number): Campaign => campaignFromZero(zeroRow({ campaignId: id, status, createdAt }));
  const rows = [row("c", "complete", 300), row("b", "filling", 100), row("d", "open", 150), row("a", "filling", 100)];

  expect(orderCampaigns(rows).map(/** The campaign id. */ (campaign) => campaign.campaignId)).toEqual(["a", "b", "d", "c"]);
});

it("maps the replica's snake-case setup to the campaign setup shape", /** The join form reads the same locked fields REST returns. */ () => {
  const identity: Identity = { userId: "alice", displayName: "Alice", role: "contributor", canReview: false };
  const row = {
    ...zeroRow(), dataset: { datasetId: "d1", name: "org/one", org: "org" }, starterMayEnd: true,
    viewers: [{ campaignId: "c1", userId: "alice", contributorRef: "my-ref", groupIds: ["g1"], isStarter: true }],
    setup: { harness: "codex", harness_version: "1.2", provider: "openai", model: "m", reasoning_effort: "high",
      options: { sandbox: "docker" }, n_attempts: 2, judge: { model: "j" }, lane: "docker" },
  };

  const campaign = campaignFromZeroDetail(row as never, identity);

  expect(campaign.setup).toEqual({ harness: "codex", harnessVersion: "1.2", provider: "openai", model: "m",
    reasoningEffort: "high", options: { sandbox: "docker" }, nAttempts: 2, judge: { model: "j" }, lane: "docker" });
  expect(campaign.viewerRef).toBe("my-ref");
  expect(campaign.viewerGroupIds).toEqual(["g1"]);
});

it("drops a replica setup that is not the REST shape", /** A malformed row cannot make a partial setting. */ () => {
  const identity: Identity = { userId: "alice", displayName: "Alice", role: "contributor", canReview: false };
  const campaign = campaignFromZeroDetail({ ...zeroRow(), dataset: null, benchmark: null, viewers: [], setup: { harness: "codex" } } as never, identity);

  expect(campaign.setup).toBeNull();
});

it("maps an empty viewer list to spectator facts while preserving admin authority", /** An admin need not participate to end a live campaign. */ () => {
  const row = { ...zeroRow(), status: "open", starterMayEnd: true, setup: null, viewers: [] };
  const identity: Identity = { userId: "alice", displayName: "Alice", role: "contributor", canReview: false };

  expect(campaignFromZeroDetail(row as never, identity)).toMatchObject({ viewerRef: null, viewerGroupIds: [], viewerCanEnd: false });
  expect(campaignFromZeroDetail(row as never, { ...identity, role: "admin" })).toMatchObject({ viewerRef: null, viewerGroupIds: [], viewerCanEnd: true });
});

it("keeps End hidden for a starter the campaign says may not end", /** The replica's persisted denial wins over the starter flag. */ () => {
  const identity: Identity = { userId: "alice", displayName: "Alice", role: "contributor", canReview: false };
  const campaign = campaignFromZeroDetail({
    ...zeroRow(), status: "open", starterMayEnd: false, dataset: null, benchmark: null, setup: null,
    viewers: [{ campaignId: "c1", userId: "alice", contributorRef: "my-ref", groupIds: [], isStarter: true }],
  } as never, identity);

  expect(campaign.viewerCanEnd).toBe(false);
});
