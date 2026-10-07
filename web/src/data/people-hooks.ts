import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  changeInvitation,
  fetchInvitations,
  fetchPeople,
  sendInvitation,
  setPersonRole,
} from "./people-client";
import { personNamesKeys } from "./person-names-hooks";

export const peopleKeys = { all: ["people"] as const, invitations: ["people", "invitations"] as const };

export function usePeople() {
  return useQuery({ queryKey: peopleKeys.all, queryFn: ({ signal }) => fetchPeople(signal) });
}

export function useSetPersonRole() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ userId, role }: { userId: string; role: "contributor" | "dev" }) =>
      setPersonRole(userId, role),
    onSuccess: () => {
      // The role label beside a name elsewhere (Owner column) is now stale too.
      void queryClient.invalidateQueries({ queryKey: personNamesKeys.all });
      return queryClient.invalidateQueries({ queryKey: peopleKeys.all });
    },
  });
}

export function useInvitations() {
  return useQuery({
    queryKey: peopleKeys.invitations,
    queryFn: ({ signal }) => fetchInvitations(signal),
  });
}

export function useSendInvitation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (email: string) => sendInvitation(email),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: peopleKeys.invitations }),
  });
}

export function useChangeInvitation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, action }: { id: string; action: "resend" | "revoke" }) =>
      changeInvitation(id, action),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: peopleKeys.invitations }),
  });
}
