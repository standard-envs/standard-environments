import { useQuery } from "@tanstack/react-query";

import {
  fetchCampaign,
  fetchCampaignComparison,
  fetchCampaigns,
  fetchCampaignTasks,
  type Campaign,
} from "./campaigns-client";

export const campaignKeys = {
  /** Everything this viewer has read about campaigns. */
  all: (userId: string) => ["campaigns", userId] as const,
  /** One page of the Campaigns tab. */
  list: (userId: string, offset: number) => ["campaigns", userId, "list", offset] as const,
  /** One campaign and every read under it. */
  detail: (userId: string, campaignId: string) => ["campaigns", userId, campaignId] as const,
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
export function useCampaign(userId: string, campaignId: string) {
  return useQuery({
    queryKey: campaignKeys.detail(userId, campaignId),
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

/** The run groups a ladder ranks against, read per status so a finish ranks on current rows. */
export function useCampaignComparison(userId: string, campaignId: string, status: Campaign["status"] | undefined) {
  return useQuery({
    queryKey: [...campaignKeys.comparison(userId, campaignId), status],
    queryFn: ({ signal }) => fetchCampaignComparison(campaignId, signal),
    enabled: status !== undefined,
    placeholderData: (previous) => previous,
  });
}
