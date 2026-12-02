import { skipToken, useQuery, useQueryClient, type QueryStatus } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";

import {
  CampaignDuplicateError,
  CampaignRangeError,
  fetchCampaign,
  fetchCampaignComparison,
  fetchCampaigns,
  fetchCampaignTasks,
  launchCampaignRange,
  type Campaign,
} from "./campaigns-client";
import { ApiRequestError } from "./client";
import type { Identity } from "@/contracts";
import { capabilitiesFor } from "@/lib/identity";
import type { ZeroCampaignDetail, ZeroCampaignListRow } from "@/lib/zero-reads";

export const campaignKeys = {
  /** Everything this viewer has read about campaigns. */
  all: (userId: string) => ["campaigns", userId] as const,
  /** One page of the Campaigns tab. */
  list: (userId: string, offset: number) => ["campaigns", userId, "list", offset] as const,
  /** One campaign and every read under it. */
  detail: (userId: string, campaignId: string) => ["campaigns", userId, campaignId] as const,
  /** Fresh detail reads started by a replica revocation. */
  authorization: (userId: string, campaignId: string) => [...campaignKeys.detail(userId, campaignId), "reauthorize"] as const,
  /** A campaign's stored tiles. */
  tasks: (userId: string, campaignId: string) => ["campaigns", userId, campaignId, "tasks"] as const,
  /** The run groups a campaign's ladder ranks against. */
  comparison: (userId: string, campaignId: string) => ["campaigns", userId, campaignId, "comparison"] as const,
  /** A viewer's unresolved comparison refusals for this tab. */
  comparisonRefusals: (userId: string) => [...campaignKeys.all(userId), "comparison-refusals"] as const,
};

type ComparisonRefusals = ReadonlyMap<string, ApiRequestError>;

/** One page of campaign cards; the replica keeps the ones on screen moving. */
export function useCampaigns(userId: string, offset: number, enabled = true) {
  return useQuery({
    queryKey: campaignKeys.list(userId, offset),
    queryFn: ({ signal }) => fetchCampaigns(offset, signal),
    enabled,
  });
}

/** One replica campaign as the list's `Campaign`, with the REST list's fields it does not carry. */
export function campaignFromZero(row: ZeroCampaignListRow): Campaign {
  const { dataset, benchmark: custom, ...campaign } = row;
  return {
    ...campaign,
    benchmark: dataset?.name ?? custom?.name ?? "",
    benchmarkOrg: dataset?.org ?? null,
    setup: null,
    viewerRef: null,
    viewerGroupIds: [],
    viewerCanEnd: false,
  };
}

/** REST's list order: filling, then running, then history, each newest first; ties by id unless told otherwise. */
export function orderCampaigns(rows: readonly Campaign[], { tieById = true }: { tieById?: boolean } = {}): Campaign[] {
  const section = /** Filling first, running second, history last. */ (status: string) => {
    if (status === "filling") return 0;
    if (status === "open") return 1;
    return 2;
  };
  return [...rows].sort(/** REST's section, then time, then id. */ (left, right) => section(left.status) - section(right.status)
    || right.createdAt - left.createdAt
    || (tieById ? (left.campaignId < right.campaignId ? -1 : left.campaignId > right.campaignId ? 1 : 0) : 0));
}

/** One campaign with this viewer's own fields; REST is the fallback when the replica has no row. */
export function useCampaign(userId: string, campaignId: string, revocation?: string, enabled = true) {
  const detail = campaignKeys.detail(userId, campaignId);
  return useQuery({
    queryKey: revocation === undefined ? detail : [...campaignKeys.authorization(userId, campaignId), revocation],
    queryFn: ({ signal }) => fetchCampaign(campaignId, signal),
    enabled,
  });
}

/** One replica campaign and its viewer row as the board's `Campaign`. */
export function campaignFromZeroDetail(row: ZeroCampaignDetail, identity: Identity): Campaign {
  const { dataset, benchmark: custom, viewers, ...campaign } = row;
  const viewer = viewers?.[0];
  const live = row.status === "filling" || row.status === "open";
  const setup = row.setup as Record<string, unknown> | null | undefined;
  return {
    ...campaign,
    benchmark: dataset?.name ?? custom?.name ?? "",
    benchmarkOrg: dataset?.org ?? null,
    setup: setup
      ? {
          harness: setup.harness as string,
          harnessVersion: setup.harness_version as string,
          provider: setup.provider as string,
          model: setup.model as string,
          reasoningEffort: (setup.reasoning_effort ?? null) as string | null,
          options: (setup.options ?? {}) as Campaign["setup"] extends null ? never : Record<string, string>,
          nAttempts: setup.n_attempts as number,
          judge: (setup.judge ?? {}) as Record<string, string>,
          lane: setup.lane as string,
        }
      : null,
    viewerRef: viewer?.contributorRef ?? null,
    viewerGroupIds: viewer?.groupIds ?? [],
    viewerCanEnd: capabilitiesFor(identity).isAdmin || (!!viewer?.isStarter && row.starterMayEnd === true && live),
  };
}

/** The stored tiles, read only when the replica is not serving this viewer. */
export function useCampaignTasks(userId: string, campaignId: string, enabled: boolean) {
  return useQuery({
    queryKey: campaignKeys.tasks(userId, campaignId),
    queryFn: ({ signal }) => fetchCampaignTasks(campaignId, signal),
    enabled,
  });
}

/** Read shared standings, with a separate cache entry after a revocation. */
export function useCampaignComparison(
  userId: string, campaignId: string, status: Campaign["status"] | undefined,
  { canRead, fallbackNeeded, revocation }: { canRead: boolean; fallbackNeeded: boolean; revocation?: string },
) {
  const queryClient = useQueryClient();
  const key = [...campaignKeys.comparison(userId, campaignId), status];
  const refusalsKey = campaignKeys.comparisonRefusals(userId);
  // A comparison starts only once REST or Zero supplies a campaign status.
  // Keep unresolved refusals for the tab so cache eviction cannot restore hidden standings.
  const { data: refusal } = useQuery<ComparisonRefusals, Error, ApiRequestError | undefined>({
    queryKey: refusalsKey,
    queryFn: skipToken,
    gcTime: Infinity,
    select: /** Read just this campaign's refusal. */ (refusals) => refusals.get(campaignId),
  });
  // Status changes refresh a REST fallback without opening a new revocation scope.
  const [confirmation, setConfirmation] = useState<{ userId: string; campaignId: string; revocation: string }>();
  const confirmed = confirmation?.userId === userId && confirmation.campaignId === campaignId && confirmation.revocation === revocation;
  /** A returning replica waits for its scoped REST comparison to succeed. */
  const needsRest = (status: QueryStatus) => fallbackNeeded ||
    (revocation !== undefined && status !== "success" && (!confirmed || status === "error"));
  const comparison = useQuery({
    queryKey: revocation === undefined ? key : [...key, revocation],
    queryFn: /** A refusal survives source changes until a read that started after it succeeds. */ async ({ signal }) => {
      const refusedBeforeRead = queryClient.getQueryData<ComparisonRefusals>(refusalsKey)?.get(campaignId);
      try {
        const result = await fetchCampaignComparison(campaignId, signal);
        if (refusedBeforeRead && !signal.aborted) {
          queryClient.setQueryData<ComparisonRefusals>(refusalsKey, /** Clear only the refusal this read began with. */ (current) => {
            if (current?.get(campaignId) !== refusedBeforeRead) return current;
            const remaining = new Map(current);
            remaining.delete(campaignId);
            return remaining;
          });
        }
        return result;
      } catch (error) {
        // The comparison route also returns 404 for an unreadable campaign.
        // The server can check access for an older request after a newer one succeeds.
        if (!signal.aborted && error instanceof ApiRequestError && [401, 403, 404].includes(error.status)) {
          queryClient.setQueryData<ComparisonRefusals>(
            refusalsKey, /** Keep other campaigns' outstanding refusals. */ (current) => new Map(current).set(campaignId, error),
          );
        }
        throw error;
      }
    },
    enabled: (query) => canRead && !refusal && status !== undefined && needsRest(query.state.status),
  });
  if (revocation !== undefined && comparison.isSuccess && !confirmed) {
    setConfirmation({ userId, campaignId, revocation });
  } else if (confirmed && comparison.isError) {
    setConfirmation(undefined);
  }
  return { comparison, refusal, usesRest: !!refusal || needsRest(comparison.status) };
}

/** Start a campaign's range and land on its board: a duplicate lands on the live one, and
 *  a part-way stop refreshes the list and comes back as the error the form shows. */
export function useStartCampaign(userId: string) {
  const router = useRouter();
  const queryClient = useQueryClient();
  return async (input: Parameters<typeof launchCampaignRange>[0]): Promise<CampaignRangeError | null> => {
    try {
      const { campaignId } = await launchCampaignRange(input);
      await queryClient.invalidateQueries({ queryKey: campaignKeys.all(userId) });
      router.push(`/campaigns/${campaignId}`);
      return null;
    } catch (cause) {
      // Review finding shown invalid: a second click before this lands starts nothing. A
      // setup holds one live campaign, so it arrives here as a duplicate of the first.
      if (cause instanceof CampaignDuplicateError) {
        router.push(`/campaigns/${cause.campaignId}?duplicate=${cause.differences.join(",")}`);
        return null;
      }
      if (!(cause instanceof CampaignRangeError)) throw cause;
      await queryClient.invalidateQueries({ queryKey: campaignKeys.all(userId) });
      return cause;
    }
  };
}
