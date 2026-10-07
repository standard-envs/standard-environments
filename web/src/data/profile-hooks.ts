import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { peopleKeys } from "./people-hooks";
import { personNamesKeys } from "./person-names-hooks";
import {
  fetchProfile,
  syncProfileEmail,
  writeProfile,
  type Profile,
  type ProfileDraft,
} from "./profile-client";

export const profileKeys = {
  own: (userId: string) => ["profile", userId] as const,
};

/** The signed-in account's own profile: a database read, safe on every page. */
export function useProfile(userId: string) {
  return useQuery({
    queryKey: profileKeys.own(userId),
    queryFn: ({ signal }) => fetchProfile(signal),
  });
}

export function useWriteProfile(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (draft: ProfileDraft) => writeProfile(draft),
    onSuccess: (profile: Profile) => {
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

export function useSyncProfileEmail(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => syncProfileEmail(),
    onSuccess: (profile: Profile) => {
      queryClient.setQueryData(profileKeys.own(userId), profile);
    },
  });
}
