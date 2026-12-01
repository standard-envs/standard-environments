import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { refusedAccess } from "@/lib/query-client";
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
  // Held rows are an earlier id set's, which REST may since have added to, so they never replace the names shown.
  const live = held ? undefined : synced;
  const queries = useQueryClient();
  // A REST map no page is reading over REST can be older than this replica answer, whichever ids it was for, so it is dropped.
  useEffect(/** Drop the cached REST maps the replica has superseded. */ () => { if (live) queries.removeQueries({ queryKey: personNamesKeys.all, type: "inactive" }); }, [live, queries]);
  // Review finding (a REST map read beside a replica answer outlives it), left as is: only the REST path shows it, under the app's
  // 30-second cache like any REST read. While the replica's answer is pending, no cached REST map shows: it may be the older one.
  const answered = synced ? live : rows === ZERO_PENDING ? undefined : query.data;
  const [shown, setShown] = useState(answered);
  if (answered && answered !== shown) setShown(answered);
  // A read refused with 403 drops the names kept from earlier answers too, so a viewer who lost access sees none.
  if (!answered && shown && refusedAccess(query.error)) setShown(undefined);
  return { data: answered ?? shown, isSuccess: synced ? !held : rows !== ZERO_PENDING && query.isSuccess };
}
