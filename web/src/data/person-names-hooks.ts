import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { fetchPersonNames } from "./person-names-client";

export const personNamesKeys = {
  /** Every names query: invalidated when a name or a role changes. */
  all: ["person-names"] as const,
  of: (userIds: readonly string[]) => ["person-names", ...userIds] as const,
};

/**
 * Names for the account ids a page shows, in one request for the distinct ids. While a new set loads, `data`
 * keeps the names already read (an id never replaces a shown name) and `isSuccess` stays false.
 */
export function usePersonNames(userIds: readonly string[]) {
  const distinct = [...new Set(userIds)].sort();
  const query = useQuery({
    queryKey: personNamesKeys.of(distinct),
    queryFn: ({ signal }) => fetchPersonNames(distinct, signal),
    enabled: distinct.length > 0,
    placeholderData: keepPreviousData,
  });
  return query.isPlaceholderData ? { ...query, isSuccess: false as const } : query;
}
