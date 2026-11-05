import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import { fetchActivity } from "./activity-client";

export const activityKeys = {
  all: ["activity"] as const,
  /** The key of one window's read, `days` long. */
  window: (days: number) => ["activity", days] as const,
};

/** The start of a window `days` long that ends now, as the API reads `since`. */
function sinceDaysAgo(days: number): string {
  return new Date(Date.now() - days * 24 * 60 * 60 * 1000).toISOString();
}

/** The owner's activity over the last `days`, re-read whenever work starts, ends or launches;
 * each read takes its cutoff as it starts, so a page left open keeps a true window. */
export function useActivity(days: number) {
  useLiveSubjects([liveSubject.activity], activityKeys.all);
  return useQuery({
    queryKey: activityKeys.window(days),
    queryFn: ({ signal }) => fetchActivity(sinceDaysAgo(days), signal),
    placeholderData: keepPreviousData,
  });
}
