import { useEffect } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { peopleKeys } from "./people-keys";
import { personNamesKeys } from "./person-names-hooks";
import {
  fetchProfile,
  PROFILE_FIELDS,
  writeProfile,
  type OnboardingDraft,
  type Profile,
  type ProfileDraft,
} from "./profile-client";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { addPendingWrite, applyPending, nextWriteSequence, usePendingWrites, useWriteExpired } from "@/lib/pending-writes";
import { zeroQueryStatus } from "@/lib/zero-query";
import { useZeroViewerProfile, type ZeroViewerProfile } from "@/lib/zero-reads";

export const profileKeys = {
  own: (userId: string) => ["profile", userId] as const,
};

/** The pending-write key for one account's profile row. */
export const profileWriteKey = (userId: string) => `profile:${userId}`;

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
    onboardingPending: row.onboardingPending,
    building: row.building,
    heardAbout: row.heardAbout,
  };
}

/** A skipped response changes only onboardingPending when the names were prefilled. */
const PROFILE_WRITE_FIELDS = [...PROFILE_FIELDS.map(/** The form field's key. */ (field) => field.key), "profileComplete", "onboardingPending", "building", "heardAbout"] as const;

/** Whether two profile-shaped values agree on every field a save writes. */
function sameProfileFields(
  left: Pick<Profile, (typeof PROFILE_WRITE_FIELDS)[number]>,
  right: Pick<Profile, (typeof PROFILE_WRITE_FIELDS)[number]>,
): boolean {
  return PROFILE_WRITE_FIELDS.every(/** Whether this field agrees. */ (field) => left[field] === right[field]);
}

/** Whether a changed replica row differs in a profile field, not only in an attached switch. */
export function profileSupersedes(previous: unknown, replica: unknown): boolean {
  if (!previous || typeof previous !== "object" || !replica || typeof replica !== "object") return false;
  return !sameProfileFields(previous as ZeroViewerProfile, replica as ZeroViewerProfile);
}

/** The signed-in account's own profile: the replica answers it, REST only when it cannot. */
export function useProfile(userId: string, owner: ProfileOwner) {
  const zero = useZeroViewerProfile(!!userId, "viewer.profile");
  const row = zero && typeof zero === "object" && "userId" in zero ? (zero as ZeroViewerProfile) : undefined;
  // A write that outlives its one shot asks REST until the replica shows its commit.
  const expired = useWriteExpired(profileWriteKey(userId), row);
  // A read that withdrew sends the page back to REST, which rechecks the session.
  const rest = useQuery({
    queryKey: profileKeys.own(userId),
    queryFn: /** REST answers when no replica row is held. */ ({ signal }) => fetchProfile(signal),
    enabled: !!userId && (row === undefined || expired) && zero !== ZERO_PENDING,
  });
  const refetchProfile = rest.refetch;
  useEffect(/** Ask REST once when a save outlives its one shot, even over a cached save answer. */ () => {
    if (expired) void refetchProfile();
  }, [expired, refetchProfile]);
  const fromZero = row !== undefined;
  const base = row ? profileFromZero(row, owner) : rest.data;
  // A save's answer stays shown until its commit reaches the replica or its one shot ends.
  const writes = usePendingWrites<Profile | undefined>(profileWriteKey(userId), row);
  const data = expired ? applyPending(rest.data ?? base, writes) : applyPending(base, writes);
  return { ...rest, ...(expired ? rest : zeroQueryStatus(fromZero, rest, zero === ZERO_PENDING)), data };
}

/** Save either form and hold its answer until the replica acknowledges it. */
export function useWriteProfile(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: /** Save through REST; the replica row follows from its commit. */ (draft: ProfileDraft | OnboardingDraft) => writeProfile(draft),
    onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
    onSuccess: /** Keep the save answer until its commit reaches the replica. */ async (profile: Profile, _draft, context) => {
      // A REST read still in flight may predate the save; cancelled, it cannot land over it.
      await queryClient.cancelQueries({ queryKey: profileKeys.own(userId) });
      // The replica's row is the read; the cached answer is the REST fallback. The pending
      // write keeps the saved values visible until the row shows that commit.
      const accepted = addPendingWrite<Profile | undefined>(profileWriteKey(userId), {
        subject: "profile",
        sequence: context?.sequence,
        apply: /** The saved profile, whatever rows are shown. */ () => profile,
        matches: /** Whether the replica row shows this save. */ (replica) => !!replica && typeof replica === "object"
          && sameProfileFields(replica as ZeroViewerProfile, profile),
        supersedes: /** A replica profile whose fields changed after this answer, even to another tab's values. */ profileSupersedes,
      });
      if (accepted) queryClient.setQueryData(profileKeys.own(userId), profile);
      // Names shown elsewhere (Owner column, People, leaderboard credits) are now stale.
      void queryClient.invalidateQueries({ queryKey: personNamesKeys.all });
      void queryClient.invalidateQueries({ queryKey: peopleKeys.all });
      void queryClient.invalidateQueries({
        predicate: (query) => query.queryKey.includes("leaderboard"),
      });
    },
  });
}
