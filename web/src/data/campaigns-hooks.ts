import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";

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
};

/** One page of campaign cards; the replica keeps the ones on screen moving. */
export function useCampaigns(userId: string, offset: number) {
  return useQuery({
    queryKey: campaignKeys.list(userId, offset),
    queryFn: ({ signal }) => fetchCampaigns(offset, signal),
  });
}

/** One campaign with this viewer's own fields, which the replica never carries. */
export function useCampaign(userId: string, campaignId: string, revokedAt?: number) {
  const detail = campaignKeys.detail(userId, campaignId);
  return useQuery({
    queryKey: revokedAt === undefined ? detail : [...campaignKeys.authorization(userId, campaignId), revokedAt],
    queryFn: ({ signal }) => fetchCampaign(campaignId, signal),
  });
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
  { canRead, fallbackNeeded, revokedAt }: { canRead: boolean; fallbackNeeded: boolean; revokedAt?: number },
) {
  const key = [...campaignKeys.comparison(userId, campaignId), status];
  /** A returning replica waits for its scoped REST comparison to succeed. */
  const needsRest = (confirmed: boolean) => fallbackNeeded || (revokedAt !== undefined && !confirmed);
  const comparison = useQuery({
    queryKey: revokedAt === undefined ? key : [...key, revokedAt],
    queryFn: ({ signal }) => fetchCampaignComparison(campaignId, signal),
    enabled: (query) => canRead && status !== undefined && needsRest(query.state.status === "success"),
  });
  return { comparison, usesRest: needsRest(comparison.isSuccess) };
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
