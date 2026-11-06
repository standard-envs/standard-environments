import { z } from "zod";

import { customBenchmarkKeys } from "./custom-benchmarks-hooks";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import {
  fetchBenchmarkLeaderboard, fetchLeaderboardGroups, fetchLeaderboardGroupsSummary, groupsSchema, pageSchema,
  previewLeaderboardGroup, saveLeaderboardGroups,
  type BenchmarkLeaderboardPage, type ComparisonGroup, type GroupKind, type LeaderboardGroups,
} from "./custom-benchmark-leaderboard";

/** Who keeps leaderboard groups: a custom benchmark, which saves its whole list, or a public dataset,
    whose public and custom groups save one at a time. */
export type GroupOwnerKind = "custom" | "dataset";

type PageOptions = { revision: string | null; offset: number; signal?: AbortSignal; groupId?: string | null; partitionId?: string | null; sort?: readonly string[] };

/** How the group bar and editor read and save one kind of owner's groups. */
export type GroupOwnerClient = {
  /** The independent model-group setup and aggregate endpoint for this owner. */
  modelGroupsPath: (ownerId: string) => string;
  /** The query key prefix of the owner's groups and pages, for reads and their invalidation. */
  key: (devUserId: string, ownerId: string) => readonly unknown[];
  /** The stored page Zero serves for a group of this owner, or null while only REST can read it. */
  zeroPage: (ownerId: string, groupId: string | null, partitionId: string | null) =>
    { benchmarkId: string; groupId: string | null; partitionId: string | null } | { datasetId: string; groupId: string; partitionId: string | null } | null;
  /** Whether a page names a saved group; a custom benchmark's default is its legacy group. */
  groupRequired: boolean;
  /** Whether a group may keep task versions apart, which needs each pool to be one run. */
  separateVersions: boolean;
  summary: (ownerId: string, signal?: AbortSignal) => Promise<Pick<LeaderboardGroups, "archived" | "groups">>;
  groups: (ownerId: string, signal?: AbortSignal) => Promise<LeaderboardGroups>;
  page: (ownerId: string, options: PageOptions) => Promise<BenchmarkLeaderboardPage>;
  save: (ownerId: string, settings: LeaderboardGroups, group: ComparisonGroup, kind: GroupKind) => Promise<unknown>;
  preview: (ownerId: string, group: ComparisonGroup, kind: GroupKind) => Promise<BenchmarkLeaderboardPage>;
  /** A saved group's route for whether its runs start an analysis when they finish. */
  watchPath: (ownerId: string, groupId: string) => string;
  /** Remove one saved group; an owner that saves its whole list has none, so the bar offers no delete. */
  remove?: (ownerId: string, groupId: string) => Promise<unknown>;
};

/** A dataset's group route. */
const datasetGroups = (datasetId: string) => `/datasets/${encodeURIComponent(datasetId)}/leaderboard/groups`;

const groupWatchSchema = z.object({ watched: z.boolean() });

/** Whether a saved group is watched. */
export async function fetchGroupWatch(path: string, signal?: AbortSignal): Promise<boolean> {
  return groupWatchSchema.parse(await fetchCustomBenchmarkJson(path, { signal })).watched;
}

/** Turn watching a saved group on or off; returns what the server kept. */
export async function saveGroupWatch(path: string, watched: boolean): Promise<boolean> {
  return groupWatchSchema.parse(await fetchCustomBenchmarkJson(path, { method: "PUT", body: JSON.stringify({ watched }) })).watched;
}

/** Every kind of group owner; a new kind is one row here, not a branch in the bar or editor. */
export const GROUP_OWNERS: Record<GroupOwnerKind, GroupOwnerClient> = {
  custom: {
    modelGroupsPath: /** A custom benchmark's model-group route. */ (id) => `/custom-benchmarks/${encodeURIComponent(id)}/leaderboard/model-groups`,
    key: customBenchmarkKeys.leaderboard,
    zeroPage: (benchmarkId, groupId, partitionId) => ({ benchmarkId, groupId, partitionId }),
    groupRequired: false,
    separateVersions: true,
    // Called at call time, not captured at load, so a test spying on these reads sees each call.
    summary: (...args) => fetchLeaderboardGroupsSummary(...args),
    groups: (...args) => fetchLeaderboardGroups(...args),
    page: (...args) => fetchBenchmarkLeaderboard(...args),
    save: /** Replace the edited group in the whole list, against the list's token. */ (id, settings, group) => {
      const saved = settings.groups.some((g) => g.group_id === group.group_id);
      return saveLeaderboardGroups(id, settings.version, saved ? settings.groups.map((g) => g.group_id === group.group_id ? group : g) : [...settings.groups, group]);
    },
    preview: (id, group) => previewLeaderboardGroup(id, group),
    watchPath: (id, groupId) => `/custom-benchmarks/${encodeURIComponent(id)}/leaderboard/groups/${encodeURIComponent(groupId)}/watch`,
  },
  dataset: {
    modelGroupsPath: /** A dataset's model-group route. */ (id) => `/datasets/${encodeURIComponent(id)}/leaderboard/model-groups`,
    key: (devUserId, datasetId) => ["dataset-groups", devUserId, datasetId] as const,
    // A dataset page always names its group, so none is served until one is chosen.
    zeroPage: (datasetId, groupId, partitionId) => (groupId ? { datasetId, groupId, partitionId } : null),
    groupRequired: true,
    separateVersions: false,
    summary: (id, signal) => GROUP_OWNERS.dataset.groups(id, signal),
    groups: async (id, signal) => groupsSchema.parse(await fetchCustomBenchmarkJson(datasetGroups(id), { signal })),
    page: async (id, { offset, signal, groupId, partitionId, sort }) => {
      const params = new URLSearchParams({ limit: "50", offset: String(offset) });
      if (partitionId) params.set("partition_id", partitionId);
      if (sort?.length) params.set("sort", sort.join(","));
      return pageSchema.parse(await fetchCustomBenchmarkJson(`${datasetGroups(id)}/${encodeURIComponent(groupId ?? "")}/leaderboard?${params}`, { signal }));
    },
    save: /** Create a new group of `kind`, or replace a saved one at the version it was read. */ (id, settings, group, kind) => {
      const saved = settings.groups.find((g) => g.group_id === group.group_id);
      // The write ignores the read-only fields the list adds to a group (kind, version, editable).
      return fetchCustomBenchmarkJson(saved ? `${datasetGroups(id)}/${encodeURIComponent(group.group_id)}` : datasetGroups(id), {
        method: saved ? "PUT" : "POST",
        body: JSON.stringify({ kind, version: saved?.version, group }),
      });
    },
    preview: async (id, group, kind) => pageSchema.parse(await fetchCustomBenchmarkJson(`${datasetGroups(id)}/preview`, {
      method: "POST", body: JSON.stringify({ kind, group }),
    })),
    watchPath: (id, groupId) => `${datasetGroups(id)}/${encodeURIComponent(groupId)}/watch`,
    remove: (id, groupId) => fetchCustomBenchmarkJson(`${datasetGroups(id)}/${encodeURIComponent(groupId)}`, { method: "DELETE" }),
  },
};
