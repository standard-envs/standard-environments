import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { addOrgMember, createOrg, deleteOrg, fetchOrgs, linkOrgGithub, removeOrgMember } from "./orgs-client";

export const orgKeys = {
  own: (userId: string) => ["orgs", userId] as const,
};

/** The signed-in user's orgs, cached per user. */
export function useOrgs(userId: string) {
  return useQuery({
    queryKey: orgKeys.own(userId),
    queryFn: ({ signal }) => fetchOrgs(signal),
  });
}

/** Every org change: run it, then refresh the user's orgs. */
export function useOrgChanges(userId: string) {
  const queryClient = useQueryClient();
  const refresh = () => queryClient.invalidateQueries({ queryKey: orgKeys.own(userId) });
  return {
    create: useMutation({
      mutationFn: ({ name, displayName }: { name: string; displayName: string | null }) =>
        createOrg(name, displayName),
      onSuccess: refresh,
    }),
    addMember: useMutation({
      mutationFn: ({ org, email }: { org: string; email: string }) => addOrgMember(org, email),
      onSuccess: refresh,
    }),
    removeMember: useMutation({
      mutationFn: ({ org, userId: member }: { org: string; userId: string }) => removeOrgMember(org, member),
      onSuccess: refresh,
    }),
    linkGithub: useMutation({
      mutationFn: ({ org, githubLogin }: { org: string; githubLogin: string | null }) =>
        linkOrgGithub(org, githubLogin),
      onSuccess: refresh,
    }),
    deleteOrg: useMutation({
      mutationFn: ({ org }: { org: string }) => deleteOrg(org),
      onSuccess: refresh,
    }),
  };
}
