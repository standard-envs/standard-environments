import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useMemo } from "react";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroPersonNames } from "@/lib/zero-reads";

import { fetchPersonNames, type PersonName } from "./person-names-client";

export const personNamesKeys = {
  /** Every REST names query: invalidated when a name or a role changes. */
  all: ["person-names"] as const,
  of: (userIds: readonly string[]) => ["person-names", ...userIds] as const,
};

/** The names read for a page's ids, and whether they answer the whole set asked. */
export type PersonNames = { readonly data: ReadonlyMap<string, PersonName> | undefined; readonly isSuccess: boolean };

/**
 * Names for the account ids a page shows: the replica's account rows, live, or a REST read of the distinct ids where no replica
 * answers. While a new set loads, `data` keeps the names already read (an id never replaces a shown name) and `isSuccess` stays false.
 */
export function usePersonNames(userIds: readonly string[]): PersonNames {
  const distinct = [...new Set(userIds)].sort();
  const { rows, held } = useZeroPersonNames(distinct);
  const synced = useMemo(() => (Array.isArray(rows) ? new Map(rows.map((row) => [row.userId, { name: row.displayName ?? null, role: row.role }])) : undefined), [rows]);
  const query = useQuery({
    queryKey: personNamesKeys.of(distinct),
    queryFn: ({ signal }) => fetchPersonNames(distinct, signal),
    enabled: distinct.length > 0 && !synced && rows !== ZERO_PENDING,
    placeholderData: keepPreviousData,
  });
  if (synced) return { data: synced, isSuccess: !held };
  if (rows === ZERO_PENDING) return { data: undefined, isSuccess: false };
  return query.isPlaceholderData ? { ...query, isSuccess: false as const } : query;
}
