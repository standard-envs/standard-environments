import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { peopleKeys } from "./people-hooks";
import { personNamesKeys } from "./person-names-hooks";
import {
  fetchProfile,
  writeProfile,
  type Profile,
  type ProfileDraft,
} from "./profile-client";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { useRestAheadOfZero, useZeroViewerProfile, type ZeroViewerProfile } from "@/lib/zero-reads";

export const profileKeys = {
  own: (userId: string) => ["profile", userId] as const,
};

/** The profile row's owner, as the verified session names them: email, name and role
 * are not copied into the replica, so they come from the same session on every page. */
type ProfileOwner = { displayName: string; email?: string | null; role: Profile["role"] };

/** One replica profile row as the page's shape; no field comes from a REST read. */
function profileFromZero(row: ZeroViewerProfile, owner: ProfileOwner): Profile {
  return {
    firstName: row.firstName,
    lastName: row.lastName,
    githubUsername: row.githubUsername,
    linkedinUrl: row.linkedinUrl,
    websiteUrl: row.websiteUrl,
    displayName: owner.displayName,
    email: owner.email ?? null,
    role: owner.role,
    profileComplete: row.profileComplete,
  };
}

/** The signed-in account's own profile: the replica answers it, REST only when it cannot. */
export function useProfile(userId: string, owner: ProfileOwner) {
  const zero = useZeroViewerProfile(!!userId, "viewer.profile");
  const row = zero && typeof zero === "object" && "userId" in zero ? (zero as ZeroViewerProfile) : undefined;
  // A read that withdrew sends the page back to REST, which rechecks the session.
  const rest = useQuery({
    queryKey: profileKeys.own(userId),
    queryFn: ({ signal }) => fetchProfile(signal),
    enabled: !!userId && row === undefined && zero !== ZERO_PENDING,
  });
  const fromZero = row !== undefined;
  // A save's answer stays shown until its commit reaches the replica.
  const restAhead = useRestAheadOfZero(fromZero, rest.dataUpdatedAt, row);
  const data = row && !restAhead ? profileFromZero(row, owner) : rest.data;
  const pending = !fromZero && rest.isPending;
  return {
    ...rest,
    data,
    isPending: pending,
    isLoading: pending,
    isError: !fromZero && rest.isError,
    error: fromZero ? null : rest.error,
  };
}

export function useWriteProfile(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (draft: ProfileDraft) => writeProfile(draft),
    onSuccess: (profile: Profile) => {
      // With the replica connected its row arrives from the save's own commit; the
      // cached answer is what the REST fallback shows meanwhile.
      queryClient.setQueryData(profileKeys.own(userId), profile);
      // Names shown elsewhere (Owner column, People, leaderboard credits) are now stale.
      void queryClient.invalidateQueries({ queryKey: personNamesKeys.all });
      void queryClient.invalidateQueries({ queryKey: peopleKeys.all });
      void queryClient.invalidateQueries({
        predicate: (query) => query.queryKey.includes("leaderboard"),
      });
    },
  });
}
