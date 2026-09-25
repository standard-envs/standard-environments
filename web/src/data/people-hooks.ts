import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { fetchPeople, setPersonRole } from "./people-client";

export const peopleKeys = { all: ["people"] as const };

export function usePeople() {
  return useQuery({ queryKey: peopleKeys.all, queryFn: ({ signal }) => fetchPeople(signal) });
}

export function useSetPersonRole() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ userId, role }: { userId: string; role: "contributor" | "dev" }) =>
      setPersonRole(userId, role),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: peopleKeys.all }),
  });
}
