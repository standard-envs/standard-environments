import { useQuery } from "@tanstack/react-query";

import { fetchPersonNames } from "./person-names-client";

export const personNamesKeys = {
  /** Every names query: invalidated when a name or a role changes. */
  all: ["person-names"] as const,
  of: (userIds: readonly string[]) => ["person-names", ...userIds] as const,
};

/** Names for the account ids a page shows, in one request for the distinct ids. */
export function usePersonNames(userIds: readonly string[]) {
  const distinct = [...new Set(userIds)].sort();
  return useQuery({
    queryKey: personNamesKeys.of(distinct),
    queryFn: ({ signal }) => fetchPersonNames(distinct, signal),
    enabled: distinct.length > 0,
  });
}
