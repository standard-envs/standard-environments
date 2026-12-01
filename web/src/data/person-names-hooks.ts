import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroPersonNames, type ZeroPersonRow } from "@/lib/zero-reads";

import { fetchPersonNames, type PersonName } from "./person-names-client";

export const personNamesKeys = {
  /** Every REST names query: invalidated when a name or a role changes. */
  all: ["person-names"] as const,
  of: (userIds: readonly string[]) => ["person-names", ...userIds] as const,
};

/** The names read for a page's ids, and whether they answer the whole set asked. */
export type PersonNames = { readonly data: ReadonlyMap<string, PersonName> | undefined; readonly isSuccess: boolean };

/** A replicated account row as the names map holds it. */
const nameEntry = ({ userId, displayName, role }: ZeroPersonRow): [string, PersonName] => [userId, { name: displayName ?? null, role }];

// Review finding (no in-app guide says an open page's names update), shown invalid: STA-129's spec adds none ("Names look the same"),
// and no check or option of any page changes.
/**
 * Names for the account ids a page shows: the replica's account rows, live, or a REST read of the distinct ids where no replica
 * answers. Until the set asked is answered, `data` keeps the names last shown (an id never replaces one) and `isSuccess` is false.
 */
export function usePersonNames(userIds: readonly string[]): PersonNames {
  // An empty id is no account, and the replica query refuses one.
  const distinct = [...new Set(userIds.filter(Boolean))].sort();
  const { rows, held } = useZeroPersonNames(distinct);
  const synced = useMemo(/** One map for each delivery of replica rows. */ () => (Array.isArray(rows) ? new Map(rows.map(nameEntry)) : undefined), [rows]);
  const query = useQuery({
    queryKey: personNamesKeys.of(distinct),
    queryFn: /** The REST read of the same ids. */ ({ signal }) => fetchPersonNames(distinct, signal),
    enabled: distinct.length > 0 && !synced && rows !== ZERO_PENDING,
  });
  // Only a new delivery replaces the names shown: held rows and a REST map cached from before can be older than they are.
  const live = held ? undefined : synced;
  const [seen, setSeen] = useState<{ rest?: PersonNames["data"]; names?: PersonNames["data"] }>({});
  const fresh = query.data === seen.rest ? undefined : query.data;
  if (query.data !== seen.rest || (live && live !== seen.names)) setSeen({ rest: query.data, names: live ?? fresh ?? seen.names });
  return { data: seen.names, isSuccess: synced ? !held : rows !== ZERO_PENDING && query.isSuccess };
}
