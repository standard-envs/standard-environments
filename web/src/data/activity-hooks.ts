import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { useLiveSubjects } from "@/lib/live-events";

import { fetchActivity } from "./activity-client";

export const activityKeys = {
  all: ["activity"] as const,
  since: (since: string) => ["activity", since] as const,
};

/** The owner's activity view, re-read whenever work starts, ends or launches. */
export function useActivity(since: string) {
  useLiveSubjects(["activity"], activityKeys.all);
  return useQuery({
    queryKey: activityKeys.since(since),
    queryFn: ({ signal }) => fetchActivity(since, signal),
    placeholderData: keepPreviousData,
  });
}
